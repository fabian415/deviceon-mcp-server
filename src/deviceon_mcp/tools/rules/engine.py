"""Threshold alert rules through DeviceOn's Rule Engine (/v1/rule-engines).

How DeviceOn stores them (RuleEngineMgmt / RuleEngineBean, verified in the backend source):
- One rule = one sensor. A rule can be shared by several devices (rule_engine_device); on each
  device the most recently applied rule per sensor wins and older ones are purged.
- POST is device-scoped and is what the Portal's rule editor uses; it also replaces the device's
  previous rule for that sensor. PUT edits the shared rule for EVERY device using it, so this
  module never uses PUT. DELETE is always sent with agentId (this device only).
- The purge after a POST deletes the superseded rule's mapping for every device, not just this
  one (sqlPurifyRuleEngineDevice has no agent filter). Replacing a rule that was applied to other
  devices therefore removes it from them too; the request summary warns about this.
- The agent's RuleEngine plugin evaluates the rule; a breach becomes a DeviceOn event and goes out
  through the Portal's notification settings.

Rule JSON matches what the Portal's editRuleEngine page builds:
    type 1 = value > max, 2 = value < min, 3 = either; unused bound is "".
    intervalTimeS = notice interval (60-3600 s), lastingTimeS = how long the breach must last (10-3600 s).
"""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp.exceptions import ToolError

from ...actions import issue_action
from ...client import DeviceOnError
from ...deps import Deps
from ...senml import to_number
from ..common.devices import device_ref, get_device_checked, ms_to_local_iso, plugin_names
from ..diagnose.metrics import DISK_FREE, DISK_PLUGIN, DISK_TOTAL, resolve_sensor

SET_ACTION = "set_alert_rule"
DELETE_ACTION = "delete_alert_rule"
RULE_PLUGIN = "RuleEngine"
LASTING_RANGE = (10, 3600)    # Portal: "Lasting Time (10 ~ 3600)"
INTERVAL_RANGE = (60, 3600)   # Portal: "Notice Interval (60 ~ 3600)"
MAX_MESSAGE = 200
_PERCENT_ALIASES = {"cpu", "memory", "mem"}


# ---- reading rules ------------------------------------------------------

def _enabled(rule: dict) -> bool:
    v = rule.get("enable")
    return v is True or (isinstance(v, str) and v.strip().lower() == "true")


def _bound(v: Any) -> float | None:
    return None if v == "" or v is None else to_number(v)


def _fmt(v: float | None) -> str:
    return "?" if v is None else (str(int(v)) if float(v).is_integer() else str(v))


def describe_condition(rule: dict) -> str:
    """Human-readable trigger, e.g. '> 85 % for 10 s'."""
    unit = rule.get("unit") or ""
    unit_s = f" {unit}" if unit and unit not in ("ON/OFF",) else ""
    hi, lo, t = _bound(rule.get("max")), _bound(rule.get("min")), rule.get("type")
    if rule.get("valuetype") == "bv":
        cond = "turns ON" if t == 1 else "turns OFF"
    elif t == 1:
        cond = f"> {_fmt(hi)}{unit_s}"
    elif t == 2:
        cond = f"< {_fmt(lo)}{unit_s}"
    elif t == 3:
        cond = f"< {_fmt(lo)} or > {_fmt(hi)}{unit_s}"
    else:
        cond = f"type {t}"
    return f"{cond} for {rule.get('lastingTimeS', '?')} s"


def _sensor_ref(plugin: str, sensor_id: str) -> str:
    """'ProcessMonitor/System Monitor Info/CPU Usage' -> 'ProcessMonitor:/System Monitor Info/CPU Usage'."""
    path = sensor_id[len(plugin):] if plugin and sensor_id.startswith(plugin) else "/" + sensor_id.split("/", 1)[-1]
    return f"{plugin}:{path}"


def compact_rule(r: dict) -> dict:
    rule = r.get("rule") if isinstance(r.get("rule"), dict) else {}
    out = {
        "rule_id": r.get("ruleId"),
        "sensor": _sensor_ref(r.get("plugin") or "", r.get("sensorId") or ""),
        "condition": describe_condition(rule),
        "enabled": _enabled(rule),
        "notice_interval_sec": rule.get("intervalTimeS"),
        "message": rule.get("msg") or None,
        "updated_at": ms_to_local_iso(r.get("updateTs")),
    }
    acts = [a for a in rule.get("action") or [] if isinstance(a, dict)]
    if acts:
        # The action target is a sensor written when the rule fires, e.g. '.../power_onoff/shutdown'.
        out["auto_actions"] = [{"write": (a.get("n") or "").split("/", 1)[-1],
                                "value": a.get("v", a.get("bv", a.get("sv"))),
                                "when": "back_to_normal" if a.get("normal") else ("once" if a.get("once") else "always")}
                               for a in acts]
    return out


async def _rules_of(deps: Deps, agent_id: str) -> list[dict]:
    try:
        return await deps.client.list_rule_engines(agent_id)
    except DeviceOnError as ex:
        raise ToolError(f"cannot read alert rules: {ex}") from ex


async def list_alert_rules(deps: Deps, did: int) -> dict:
    dev = await get_device_checked(deps, did)
    rules = await _rules_of(deps, dev["agentId"])
    out: dict = {"device": device_ref(dev), "total": len(rules), "rules": [compact_rule(r) for r in rules]}
    if dev.get("connected") and RULE_PLUGIN not in plugin_names(dev):
        out["note"] = f"device has no '{RULE_PLUGIN}' plugin; stored rules are not evaluated on it."
    return out


# ---- building a rule ----------------------------------------------------

def _check_range(name: str, v: int, lo_hi: tuple[int, int]) -> None:
    if not lo_hi[0] <= v <= lo_hi[1]:
        raise ToolError(f"{name} must be {lo_hi[0]}-{lo_hi[1]} seconds (DeviceOn limit), got {v}.")


def build_rule(agent_id: str, sensor_id: str, above: float | None, below: float | None, unit: str,
               lasting_sec: int, interval_sec: int, enabled: bool, message: str, action: list,
               current: float | None) -> dict:
    """Rule JSON in the exact shape of the Portal's rule editor (editRuleEngine.saveRule)."""
    rule_type = 3 if above is not None and below is not None else (1 if above is not None else 2)
    if unit == "%":
        start, end = 0, 100
    else:  # only drives the Portal's slider; make it contain the thresholds and the current value
        vals = [v for v in (above, below, current) if v is not None]
        start = min([0.0, *vals])
        end = max([100.0, *(v * 2 for v in vals)])
        start, end = (int(start) if float(start).is_integer() else start), (int(end) if float(end).is_integer() else end)
    rule: dict[str, Any] = {
        "enable": "true" if enabled else "false",
        "valuetype": "v",
        "startVal": start,
        "endVal": end,
        "max": above if above is not None else "",
        "min": below if below is not None else "",
        "unit": unit,
        "bu": "",
        "intervalTimeS": interval_sec,
        "lastingTimeS": lasting_sec,
        "type": rule_type,
        "n": f"{agent_id}/{sensor_id}",
        "action": action,
    }
    if message:
        rule["msg"] = message
    return rule


def _same_rule(old: dict, new: dict) -> bool:
    keys = ("type", "lastingTimeS", "intervalTimeS", "unit")
    return (all(old.get(k) == new.get(k) for k in keys)
            and _bound(old.get("max")) == _bound(new.get("max"))
            and _bound(old.get("min")) == _bound(new.get("min"))
            and _enabled(old) == _enabled(new)
            and (old.get("msg") or "") == (new.get("msg") or "")
            and (old.get("action") or []) == (new.get("action") or []))


async def _current_value(deps: Deps, dev: dict, plugin: str, path: str) -> tuple[bool, Any]:
    """(sensor_found, value) from latestdata?sensorId=, which answers {"itemList": [{"v"|"sv"|"bv"}]}."""
    data = await deps.client.get_latest_data(dev["did"], dev["agentId"], plugin, path)
    items = [i for i in (data or {}).get("itemList") or [] if isinstance(i, dict)]
    # For a sensorId that does not exist, DeviceOn answers the plugin's WHOLE latest payload as
    # itemList[0] (verified 2026-11-25), so only an item that names this sensor counts.
    for i in items:
        if i.get("sensorId") == path or ("sensorId" not in i and "n" in i and any(k in i for k in ("v", "bv", "sv"))):
            return True, i.get("v", i.get("bv", i.get("sv")))
    return False, None


async def request_set_alert_rule(
    deps: Deps, did: int, sensor: str, above: float | None, below: float | None,
    lasting_sec: int = 10, notice_interval_sec: int = 60, message: str = "", enabled: bool = True,
    unit: str | None = None, reason: str = "",
) -> dict:
    if above is None and below is None:
        raise ToolError("give 'above' (alert when the value goes over it), 'below', or both.")
    if above is not None and below is not None and below >= above:
        raise ToolError(f"with both bounds the alert fires outside [{below}, {above}]; 'below' must be < 'above'.")
    _check_range("lasting_sec", lasting_sec, LASTING_RANGE)
    _check_range("notice_interval_sec", notice_interval_sec, INTERVAL_RANGE)
    message = (message or "").strip()
    if len(message) > MAX_MESSAGE:
        raise ToolError(f"message is limited to {MAX_MESSAGE} characters.")

    dev = await get_device_checked(deps, did)
    plugin, path = await resolve_sensor(deps, dev, sensor)
    sensor_id = plugin + path   # rule-engine form: '<plugin>/<path>'
    online = bool(dev.get("connected"))
    plugins = plugin_names(dev)
    warnings: list[str] = []
    if online and RULE_PLUGIN not in plugins:
        raise ToolError(f"device {did} has no '{RULE_PLUGIN}' plugin, so it cannot evaluate alert rules.")
    if online and plugin not in plugins:
        raise ToolError(f"device {did} has no plugin '{plugin}'. Plugins: {', '.join(plugins)}")
    if not online:
        warnings.append("device is offline: the rule is saved now and sent to the agent when it reconnects; "
                        "sensor and plugins could not be checked.")

    try:
        found, current = await _current_value(deps, dev, plugin, path)
    except DeviceOnError as ex:
        found, current = True, None
        warnings.append(f"could not read the sensor's current value ({ex}); sensor id is NOT verified.")
    if online and not found:
        raise ToolError(f"device {did} reports no sensor '{plugin}:{path}'. Check the path with get_current_metrics "
                        "or the Portal's data page.")
    if current is not None and to_number(current) is None:
        raise ToolError(f"{plugin}:{path} is not numeric (now {current!r}); only numeric thresholds are supported.")
    cur = to_number(current)

    existing = next((r for r in await _rules_of(deps, dev["agentId"]) if r.get("sensorId") == sensor_id), None)
    old_rule = existing.get("rule") if existing and isinstance(existing.get("rule"), dict) else None
    if unit is None:
        if sensor.strip().lower() in _PERCENT_ALIASES:
            unit = "%"
        elif old_rule and old_rule.get("unit"):
            unit = old_rule["unit"]
        elif plugin == DISK_PLUGIN and path.endswith(("/" + DISK_FREE, "/" + DISK_TOTAL)):
            unit = "MB"
        else:
            unit = ""
    if unit == "%":
        for name, v in (("above", above), ("below", below)):
            if v is not None and not 0 <= v <= 100:
                raise ToolError(f"{name}={v} is outside 0-100 for a percentage sensor.")

    # Keep an automatic action configured in the Portal; this tool only manages the alert itself.
    action = list((old_rule or {}).get("action") or [])
    rule = build_rule(dev["agentId"], sensor_id, above, below, unit, lasting_sec, notice_interval_sec,
                      enabled, message, action, cur)

    summary: dict[str, Any] = {
        "device": device_ref(dev),
        "sensor": f"{plugin}:{path}",
        "current_value": cur,
        "new_rule": {"condition": describe_condition(rule), "enabled": enabled,
                     "notice_interval_sec": notice_interval_sec, "message": message or None},
        "replaces": compact_rule(existing) if existing else None,
        "reason": reason or None,
    }
    if old_rule is not None and _same_rule(old_rule, rule):
        return {"status": "unchanged", "summary": summary,
                "note": f"rule #{existing.get('ruleId')} already has exactly these settings; nothing to do."}
    if existing:
        warnings.append(f"replaces rule #{existing.get('ruleId')} on this device. DeviceOn also removes rule "
                        f"#{existing.get('ruleId')} from any OTHER device it was applied to (e.g. with the Portal's "
                        "'apply to devices/group'); re-apply it there if needed.")
    if action:
        warnings.append(f"keeps the existing automatic action(s): {compact_rule(existing).get('auto_actions')}.")
    if enabled and cur is not None and ((above is not None and cur > above) or (below is not None and cur < below)):
        warnings.append(f"current value {_fmt(cur)} already breaches the threshold: expect an alert within "
                        f"{lasting_sec} s, then every {notice_interval_sec} s while it lasts.")

    params = {"did": did, "agent_id": dev["agentId"], "plugin": plugin, "sensor_id": sensor_id, "rule": rule,
              "replaces_rule_id": existing.get("ruleId") if existing else None}
    return await issue_action(deps, SET_ACTION, params, summary, warnings)


async def execute_set(deps: Deps, params: dict) -> dict:
    try:
        resp = await deps.client.add_rule_engine(params["agent_id"], params["plugin"], params["sensor_id"], params["rule"])
    except DeviceOnError as ex:
        raise ToolError(f"saving the alert rule failed: {ex}") from ex
    if not (resp or {}).get("result"):
        raise ToolError(f"DeviceOn did not accept the rule: {resp}")
    saved = None
    try:
        saved = next((r for r in await deps.client.list_rule_engines(params["agent_id"])
                      if r.get("sensorId") == params["sensor_id"]), None)
    except DeviceOnError:
        pass
    return {
        "status": "saved" if saved else "sent_unverified",
        "rule": compact_rule(saved) if saved else None,
        "note": "DeviceOn pushes the rule to the agent's RuleEngine plugin; alerts appear as DeviceOn events and "
                "use the Portal's notification settings (e-mail etc.).",
    }


# ---- deleting a rule ----------------------------------------------------

async def request_delete_alert_rule(deps: Deps, did: int, rule_id: int, reason: str = "") -> dict:
    dev = await get_device_checked(deps, did)
    rules = await _rules_of(deps, dev["agentId"])
    target = next((r for r in rules if r.get("ruleId") == rule_id), None)
    if target is None:
        ids = [r.get("ruleId") for r in rules]
        raise ToolError(f"rule #{rule_id} is not in effect on device {did}. Rules on it: {ids or 'none'} "
                        "(see list_alert_rules).")
    warnings = []
    if not dev.get("connected"):
        warnings.append("device is offline: the agent keeps evaluating the old rule until it reconnects.")
    summary = {"device": device_ref(dev), "delete": compact_rule(target),
               "scope": "this device only (other devices sharing the rule keep it)", "reason": reason or None}
    params = {"did": did, "agent_id": dev["agentId"], "rule_id": rule_id}
    return await issue_action(deps, DELETE_ACTION, params, summary, warnings)


async def execute_delete(deps: Deps, params: dict) -> dict:
    try:
        resp = await deps.client.delete_rule_engine(params["rule_id"], params["agent_id"])
    except DeviceOnError as ex:
        raise ToolError(f"deleting the alert rule failed: {ex}") from ex
    if not (resp or {}).get("result"):
        raise ToolError(f"DeviceOn did not delete the rule: {resp}")
    gone = None
    try:
        gone = all(r.get("ruleId") != params["rule_id"] for r in await deps.client.list_rule_engines(params["agent_id"]))
    except DeviceOnError:
        pass
    return {"status": "deleted" if gone else ("still_listed" if gone is False else "sent_unverified"),
            "rule_id": params["rule_id"]}
