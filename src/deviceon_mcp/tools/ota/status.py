"""Read-only OTA queries: update candidates, installable devices, per-device status/history, job results.

Data sources (WebApp com.rest.ota / DeviceGroupMgmt, read 2026-12):
- GET /v1/devicegroups/devices: each device carries
    upgrade      (bool) a newer DeviceOn agent package is in the OTA repository (Worker OTACtrl)
    upgradeapp   (bool) an app update is available
    upgradeimg   null, or {"platform", "current_version", "upgrade": bool, "packages": [
                     {"stgId", "pkgOwnerId", "pkgName", "pkgVersion", "target_version", "isVerified", "checkedAt"}]}
                 = image packages the agent validated as installable (PackageDeviceCheck INSTALLABLE)
    lock         "None", or the operation holding the device ("OTA: Device is upgrading package...")
  GET /v1/devices/{did} has upgrade/upgradeapp/lock but no upgradeimg and no groups.
- OTA events (category OTA) carry the exact failure reason; see codes.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from mcp.server.fastmcp.exceptions import ToolError

from ...client import DeviceOnError
from ...deps import Deps
from ..common.devices import agent_id, device_ref, get_device_checked, ms_to_local_iso
from . import codes

MAX_GROUPS = 10
_ORDINALS = {name: i for i, name in enumerate(codes.ERROR_CODES)}   # Java enum declaration order
# EStatusCode values that mean a job is still running (DeviceUpgradeStatusBean's "doing" filter).
RUNNING = {"IN_DOWNLOAD_QUEUE", "DOWNLOAD_START", "DOWNLOADING", "IN_DEPLOY_QUEUE", "DEPLOY_START",
           "DEPLOYING", "IN_UNINSTALL_QUEUE", "UNINSTALL_START", "UNINSTALLING"}


def _iso(value: Any) -> Any:
    """Epoch ms -> local ISO; strings (org.json renders java.sql.Timestamp as text) pass through."""
    if isinstance(value, (int, float)):
        return ms_to_local_iso(value)
    return value or None


def fix_status_error(reported: str | None) -> dict | None:
    """Undo the backend's ordinal mix-up in status APIs (see client.ota_last_failed).

    The stored code N comes back as the name of the N-th enum constant, so the name's ordinal
    IS the stored code. Returns {"name", "code", "message"} of the real error, or None."""
    if not reported or reported not in _ORDINALS:
        return None
    return codes.lookup(number=_ORDINALS[reported]) or codes.lookup(reported)


async def list_entry(deps: Deps, dev: dict) -> dict:
    """The device's row from /v1/devicegroups/devices (has upgradeimg and devicegroups)."""
    aid = agent_id(dev)
    try:
        data = await deps.client.list_devices(like=aid, like_field="agentId", page_size=5)
    except DeviceOnError:
        return {}
    for d in (data or {}).get("devices") or []:
        if agent_id(d) == aid:
            return d
    return {}


def update_info(d: dict) -> dict:
    """What the Portal knows is available for one device."""
    img = d.get("upgradeimg") if isinstance(d.get("upgradeimg"), dict) else None
    out: dict[str, Any] = {
        "agent_update_available": bool(d.get("upgrade")),
        "app_update_available": bool(d.get("upgradeapp")),
        "image": None,
    }
    if img is not None:
        pkgs = [{
            "pkg_name": p.get("pkgName"),
            "target_version": p.get("target_version") or p.get("pkgVersion"),
            "verified_package": p.get("isVerified"),
            "validated_at": _iso(p.get("checkedAt")),
        } for p in img.get("packages") or [] if isinstance(p, dict)]
        out["image"] = {
            "platform": img.get("platform"),
            "current_version": img.get("current_version") or None,
            "installable_packages": pkgs,
        }
    return out


def has_update(info: dict, kind: str) -> bool:
    img = bool(info["image"] and info["image"]["installable_packages"])
    return {"agent": info["agent_update_available"], "app": info["app_update_available"], "image": img,
            "any": info["agent_update_available"] or info["app_update_available"] or img}[kind]


async def list_ota_candidates(deps: Deps, filter: str | None = None, kind: str = "any",
                              online_only: bool = False, limit: int = 50) -> dict:
    if kind not in ("any", "agent", "app", "image"):
        raise ToolError("kind must be one of any, agent, app, image.")
    limit = max(1, min(limit, 100))
    try:
        data = await deps.client.list_devices(like=filter or None, connected=True if online_only else None, page_size=100)
    except DeviceOnError as ex:
        raise ToolError(f"cannot list devices: {ex}") from ex
    rows = (data or {}).get("devices") or []
    found, image_platforms = [], 0
    for d in rows:
        info = update_info(d)
        image_platforms += info["image"] is not None
        if not has_update(info, kind):
            continue
        lock = d.get("lock")
        found.append({
            **device_ref(d), "agent_version": d.get("version"),
            **({"locked_by": lock} if lock not in (None, "", codes.NONE_LOCK) else {}),
            **info,
        })
    out: dict[str, Any] = {
        "kind": kind, "scanned_devices": len(rows), "total_devices": (data or {}).get("total", len(rows)),
        "candidates": len(found), "devices": found[:limit],
        "notes": [
            "agent/app: a newer package exists in the OTA repository for the device's agent tag.",
            "image: packages the device's agent already validated as installable (hardware, base version, "
            "storage layout); devices of a supported platform with none listed have nothing validated yet.",
            "Before installing, run check_ota_readiness(did, pkg_name) on the device.",
        ],
    }
    if len(found) > limit:
        out["truncated"] = f"{len(found) - limit} more candidates; narrow with filter or kind."
    if out["total_devices"] > len(rows):
        out["notes"].append(f"only the first {len(rows)} of {out['total_devices']} devices were scanned; use filter.")
    return out


async def _group_ids(deps: Deps, group: str | None) -> list[tuple[int, str | None]]:
    if group is not None and str(group).strip().isdigit():
        return [(int(str(group).strip()), None)]
    try:
        data = await deps.client.list_devices(page_size=100)
    except DeviceOnError as ex:
        raise ToolError(f"cannot list devices to find device groups: {ex}") from ex
    groups: dict[int, str | None] = {}
    for d in (data or {}).get("devices") or []:
        for g in d.get("devicegroups") or []:
            if isinstance(g, dict) and isinstance(g.get("gid"), int):
                groups.setdefault(g["gid"], g.get("name"))
    if group:
        groups = {gid: n for gid, n in groups.items() if (n or "").lower() == str(group).strip().lower()}
        if not groups:
            raise ToolError(f"no device group named '{group}' among your devices; pass the gid instead.")
    if not groups:
        raise ToolError("no device groups found; pass group=<gid>.")
    return list(groups.items())[:MAX_GROUPS]


async def list_installable_devices(deps: Deps, pkg_name: str | None = None, group_type: str | None = None,
                                   version: str | None = None, group: str | None = None) -> dict:
    pkg_name = (pkg_name or "").strip() or None
    group_type = (group_type or "").strip() or None
    version = (version or "").strip() or None
    if bool(pkg_name) == bool(group_type):
        raise ToolError("pass either pkg_name (e.g. from list_ota_candidates) or group_type + version.")
    if pkg_name and "-" not in pkg_name:
        raise ToolError("pkg_name must be the full package name, '<type>-<version>...' (e.g. as list_ota_candidates shows it).")
    if group_type and not version:
        raise ToolError("group_type needs version.")
    groups = await _group_ids(deps, group)
    devices: dict[str, dict] = {}
    errors = []
    for gid, gname in groups:
        try:
            rows = await deps.client.ota_installable_devices(gid, pkg_name, group_type, version)
        except DeviceOnError as ex:
            if ex.status == 400:
                raise ToolError(f"the server rejected the package ({pkg_name or f'{group_type} {version}'}): "
                                "unknown package type or bad name.") from ex
            errors.append(f"group {gid}: {ex}")
            continue
        for r in rows:
            entry = devices.setdefault(str(r.get("agentid")), {"did": r.get("did"), "name": r.get("name"), "groups": []})
            entry["groups"].append(gname or gid)
    out: dict[str, Any] = {
        "package": pkg_name or {"group_type": group_type, "version": version},
        "groups_checked": [{"gid": g, "name": n} for g, n in groups],
        "installable": len(devices),
        "devices": list(devices.values()),
        "notes": ["Server-side filter: online devices whose agent tag matches the package, that do not already "
                  "have this version and have no install of it running. It does not check disk space, protection "
                  "or locks; run check_ota_readiness before installing."],
    }
    if errors:
        out["errors"] = errors
    if len(groups) == MAX_GROUPS:
        out["notes"].append(f"only the first {MAX_GROUPS} groups were checked; pass group to choose one.")
    return out


def _running_item(s: dict) -> dict:
    item: dict[str, Any] = {
        "package": s.get("pkgName"), "title": s.get("title") or None, "status": s.get("statusCode"),
        "percent": s.get("percent"), "since": _iso(s.get("ts")), "retry_count": s.get("retryCnt"),
        "action": s.get("action"),
    }
    err = fix_status_error(s.get("errorCode"))
    if err and err["name"] != "SUCCESS":
        item["error"] = err
    if s.get("msg"):
        item["message"] = codes.strip_tk(s["msg"])[:300]
    return {k: v for k, v in item.items() if v not in (None, "")}


def _schedule_item(s: dict) -> dict:
    def stamp(prefix: str) -> str | None:
        parts = [s.get(f"{prefix}{k}") or 0 for k in ("Year", "Month", "Day", "Hour", "Minute", "Second")]
        return None if not parts[0] else "{:04d}-{:02d}-{:02d} {:02d}:{:02d}:{:02d}".format(*parts)
    out = {"package_type": s.get("pkgType"), "action": s.get("actType"), "type": s.get("scheduleType"),
           "mode": s.get("upgradeMode"), "start": stamp("start"), "end": stamp("end"),
           "group": s.get("groupName") if s.get("gid") else None}
    return {k: v for k, v in out.items() if v not in (None, "")}


def _parse_error_msg(text: Any) -> dict | None:
    """Best parsed OTA event inside a summary's errorMsg.

    InformationsFromDB.setOTADeviceInfoFromEvent joins event messages with CRLF; a single event's
    installer output follows its first line after a bare LF, so split on CRLF only."""
    best = None
    for chunk in str(text or "").split("\r\n"):
        p = codes.parse_ota_event_message(chunk)
        if p and (best is None or (p.get("error", {}).get("name") not in (None, "FAILED", "SUCCESS"))):
            best = p
    return best


def history_item(e: dict) -> dict:
    name = e.get("errorCode") or None
    msg = e.get("errorMsg")
    parsed = _parse_error_msg(msg)
    if name == "SUCCESS":
        result = "success"
    elif name == "WAIT_RESULT":
        result = "no_result_yet" if "DEPLOYING" in str(msg or "") else "no_result_recorded"
    elif name in ("DOWNLOAD_FAILED", "DEPLOY_FAILED", "UNINSTALL_FAILED", "FAILED"):
        result = "failed"
    elif name == "PACKAGE_EXIST":
        result = "already_installed"
    elif name:
        result = "not_started"   # pre-check refusal (offline, protected, locked, old agent ...)
    else:
        result = "unknown"
    item: dict[str, Any] = {
        "session_id": e.get("sessionId"),
        "time": _iso(e.get("otaTs")),
        "action": e.get("otaAct"),
        "package": e.get("pkgName") or " ".join(x for x in (e.get("pkgGroup"), e.get("pkgVer")) if x) or None,
        "result": result,
    }
    err = (parsed or {}).get("error") or codes.lookup(name)
    if result not in ("success", "no_result_yet", "no_result_recorded") and err:
        item["error"] = err
    if parsed and parsed.get("agent_error_number") is not None:
        item["agent_error_number"] = parsed["agent_error_number"]
    if parsed and parsed.get("installer_output"):
        item["installer_output"] = parsed["installer_output"]
    dur = e.get("otaDuration")
    if isinstance(dur, (int, float)) and dur >= 0:
        item["duration_sec"] = round(dur / 1000)
    if result != "success" and msg and not parsed:
        item["message"] = codes.strip_tk(msg)[:300]
    return {k: v for k, v in item.items() if v not in (None, "")}


async def ota_events(deps: Deps, dev: dict, days: int, amount: int = 100) -> list[dict]:
    """OTA result events of one device, newest first, parsed."""
    end = datetime.fromtimestamp(deps.now_ms() / 1000, tz=timezone.utc) + timedelta(minutes=1)
    data = await deps.client.list_events(agent_id(dev), end - timedelta(days=days), end, amount, category="OTA")
    out = []
    for e in sorted((data or {}).get("events") or [], key=lambda x: x.get("unix_ts") or 0, reverse=True):
        if not isinstance(e, dict):
            continue
        parsed = codes.parse_ota_event_message(e.get("message"))
        item: dict[str, Any] = {"time": ms_to_local_iso(e.get("unix_ts")), "ts": e.get("unix_ts"),
                                "severity": e.get("severity"), "subtype": e.get("subtype")}
        if parsed:
            item.update(parsed)
        else:
            item["message"] = codes.strip_tk(e.get("message"))[:300]
        out.append(item)
    return out


def is_failure(ev: dict) -> bool:
    sev = str(ev.get("severity") or "").lower()
    name = (ev.get("error") or {}).get("name")
    return sev.startswith("err") and name != "SUCCESS"


async def get_ota_status(deps: Deps, did: int, history_days: int = 7) -> dict:
    history_days = max(1, min(history_days, 90))
    dev = await get_device_checked(deps, did)
    aid = agent_id(dev)
    notes: list[str] = []
    out: dict[str, Any] = {"device": {**device_ref(dev), "agent_version": dev.get("version")}}
    lock = dev.get("lock")
    if lock not in (None, "", codes.NONE_LOCK):
        out["device"]["locked_by"] = lock

    try:
        running = [_running_item(s) for s in await deps.client.ota_install_status(aid)]
        out["in_progress"] = [r for r in running if r.get("status") in RUNNING] or []
    except DeviceOnError as ex:
        out["in_progress"] = None
        notes.append(f"in-progress status unavailable: {ex}")

    try:
        out["schedules"] = [_schedule_item(s) for s in await deps.client.ota_device_schedules(aid)]
    except DeviceOnError as ex:
        out["schedules"] = None
        notes.append(f"OTA schedules unavailable: {ex}")

    end = datetime.fromtimestamp(deps.now_ms() / 1000, tz=timezone.utc) + timedelta(minutes=1)
    history: list[dict] | None = None
    try:
        data = await deps.client.ota_device_summary(aid, end - timedelta(days=history_days), end)
        history = [history_item(e) for e in (data or {}).get("e") or [] if isinstance(e, dict)]
        if (data or {}).get("total", 0) > len(history):
            notes.append(f"{data['total'] - len(history)} older OTA jobs in the window are not shown.")
        out["history_source"] = "ota_jobs"
    except DeviceOnError as ex:
        notes.append(f"OTA job summary unavailable ({ex}); using OTA events instead.")
    if history is None:
        try:
            events = await ota_events(deps, dev, history_days)
            history = [{k: v for k, v in ev.items() if k != "ts"} for ev in events]
            out["history_source"] = "ota_events"
        except DeviceOnError as ex:
            notes.append(f"OTA events unavailable: {ex}")
            history = []
    out["history_days"] = history_days
    out["history"] = history
    failures = [h for h in history if h.get("result") in ("failed", "not_started") or is_failure(h)]
    if failures:
        out["last_failure"] = failures[0]
        notes.append("For the cause and how to fix it: diagnose_ota_failure(did).")
    if lock and str(lock).startswith(codes.OTA_LOCK_PREFIX) and out.get("in_progress") == []:
        notes.append("The device still holds an OTA lock but no job is running; new OTA jobs will be refused "
                     "(DEVICE_LOCKED) until the lock is cleared. The lock is released when the agent reports the "
                     "deploy result; restarting the agent usually makes it report again.")
    out["notes"] = notes
    return out


async def get_ota_batch_result(deps: Deps, session_id: int, failed_only: bool = True, limit: int = 50) -> dict:
    limit = max(1, min(limit, 100))
    try:
        data = await deps.client.ota_batch_detail(session_id, success=not failed_only, obtain_cnt=limit)
    except DeviceOnError as ex:
        raise ToolError(f"cannot read OTA job {session_id}: {ex}") from ex
    rows = [r for r in (data or {}).get("e") or [] if isinstance(r, dict)]
    devices = []
    by_reason: dict[str, int] = {}
    for r in rows:
        item = history_item(r)
        item.pop("session_id", None)
        item = {"agent_id": r.get("devId"), "name": r.get("devName"), "agent_version": r.get("agentVer"), **item}
        reason = (item.get("error") or {}).get("name") or item["result"]
        by_reason[reason] = by_reason.get(reason, 0) + 1
        devices.append({k: v for k, v in item.items() if v not in (None, "")})
    out: dict[str, Any] = {
        "session_id": session_id,
        "showing": "failed" if failed_only else "succeeded",
        "total": (data or {}).get("total", len(rows)),
        "returned": len(devices),
        "devices": devices,
    }
    if failed_only:
        out["failures_by_reason"] = by_reason
        if devices:
            out["notes"] = ["Same reason on many devices points to the package or the storage; different reasons "
                            "point to the devices. diagnose_ota_failure(did) digs into one device."]
    return out
