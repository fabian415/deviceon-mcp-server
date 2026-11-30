"""Network adapters: current usage (get_current_metrics) and a short throughput measurement.

What the NetMonitor plugin reports (verified on Windows 10/11 and Ubuntu agents, 2026-11-25):
- Periodic auto-report (~60 s, stored in history): ONLY netUsage per adapter =
  % of the adapter's link speed. Ubuntu repeats adapters in the list, so entries are de-duplicated.
- Full data (plugin_live_data, refreshed only by an intermittent report, otherwise possibly
  hours old): adapterName, adapterDescription, type, netStatus ("Connected"/"Disconnect"),
  "Link SpeedMbps", sendThroughput / recvThroughput (% of link speed; send + recv = netUsage),
  sendDataInterval / recvDataInterval (bytes/s).
Quirks:
- recvDataInterval stays 0 on Windows while recvThroughput is not, so Mbps is computed as
  % x link speed. The byte counters are only a fallback when the link speed is unknown.
- "Link SpeedMbps" 4294 is 2^32 bps overflowing (virtual adapters): treated as unknown.
- Adapter group names are escaped like volume names: "Index2@2DEthernet 2" = "Index2-Ethernet 2".
  Localized names come through as proper Unicode ("乙太網路").
- Linux lists every docker bridge / veth; idle virtual adapters are hidden.
- During an intermittent report the agent uploads every 2 s but refreshes values every ~6 s.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from mcp.server.fastmcp.exceptions import ToolError

from ...client import DeviceOnError
from ...deps import Deps, ProgressFn
from ...senml import entries_to_dict, snapshot_ts_ms, to_number
from ..common.devices import _plugin_names, get_device_checked, require_online
from .metrics import _unescape

NET_PLUGIN = "NetMonitor"
LIST_KEY = "netMonInfoList"
OVERFLOW_LINK_MBPS = 4294
BUSY_PCT = 80.0
MAX_ADAPTERS = 8
REPORT_INTERVAL_SEC = 2
IDLE_PCT = 0.001   # below this share of the link speed an adapter counts as idle (background chatter)
_VIRTUAL_NAME = re.compile(r"(?i)^(br-|docker|veth|virbr|l4tbr|lo$|vEthernet)")
_VIRTUAL_DESC = re.compile(r"(?i)virtual|hyper-v|wi-fi direct|loopback")


@dataclass
class Adapter:
    bn: str
    values: dict = field(default_factory=dict)

    @property
    def connected(self) -> bool:
        return str(self.values.get("netStatus") or "").lower() == "connected"

    @property
    def link_mbps(self) -> float | None:
        v = to_number(self.values.get("Link SpeedMbps"))
        return None if not v or int(v) == OVERFLOW_LINK_MBPS else v

    @property
    def name(self) -> str:
        n = str(self.values.get("adapterName") or "")
        if n:
            return n
        label = _unescape(self.bn)
        return label.split("-", 1)[1] if label.startswith("Index") and "-" in label else label

    @property
    def virtual(self) -> bool:
        desc = str(self.values.get("adapterDescription") or "")
        return bool(_VIRTUAL_NAME.match(self.name) or _VIRTUAL_DESC.search(desc))

    def pct(self, key: str) -> float | None:
        return to_number(self.values.get(key))


def parse_adapters(body: dict) -> dict[str, Adapter]:
    out: dict[str, Adapter] = {}
    for item in body.get(LIST_KEY) or []:
        if isinstance(item, dict) and item.get("bn"):
            out[str(item["bn"])] = Adapter(str(item["bn"]), entries_to_dict(item.get("e")))
    return out


def usage_sensor(bn: str) -> str:
    return f"{NET_PLUGIN}:/{LIST_KEY}/{bn}/netUsage"


def _mbps(pct: float | None, link: float | None) -> float | None:
    return None if pct is None or link is None else pct / 100 * link


def _r(v: float | None, nd: int = 3) -> float | None:
    return None if v is None else round(v, nd)


# ---- get_current_metrics part --------------------------------------------

async def get_network(deps: Deps, dev: dict) -> tuple[dict | None, list[str]]:
    """Fresh usage % from the auto-report, adapter names / link speed / status from the full data."""
    did, agent = dev["did"], dev["agentId"]
    try:
        auto = (await deps.client.get_latest_data(did, agent, NET_PLUGIN, source="autoreport")).get(NET_PLUGIN) or {}
    except DeviceOnError as ex:
        return None, [f"network info unavailable: {ex}"]
    try:
        live = (await deps.client.get_latest_data(did, agent, NET_PLUGIN)).get(NET_PLUGIN) or {}
    except DeviceOnError:
        live = {}
    usage, info = parse_adapters(auto), parse_adapters(live)
    if not usage and not info:
        return None, ["NetMonitor reported no adapters."]

    has_info = any("netStatus" in a.values for a in info.values())
    rows, hidden = [], 0
    for bn in dict.fromkeys([*usage, *info]):
        a = info.get(bn) or Adapter(bn)
        pct = usage[bn].pct("netUsage") if bn in usage else a.pct("netUsage")
        idle = (pct or 0) < IDLE_PCT
        if (has_info and not (a.connected and (a.link_mbps or not idle))) or (idle and (a.virtual or not has_info)):
            hidden += 1
            continue
        link = a.link_mbps
        rows.append({
            "adapter": a.name,
            "link_mbps": link,
            "usage_pct": _r(pct, 4),
            "usage_mbps": _r(_mbps(pct, link)),
            "usage_sensor": usage_sensor(bn),
        })
    rows.sort(key=lambda r: r["usage_pct"] or 0, reverse=True)
    hidden += max(0, len(rows) - MAX_ADAPTERS)
    net: dict = {"adapters": rows[:MAX_ADAPTERS]}
    if hidden:
        net["hidden_adapters"] = hidden
    now = deps.now_ms()
    if (ts := snapshot_ts_ms(auto)) is not None:
        net["usage_age_sec"] = max(0, round((now - ts) / 1000))
    if (ts := snapshot_ts_ms(live)) is not None:
        net["adapter_info_age_sec"] = max(0, round((now - ts) / 1000))

    notes = []
    if not has_info:
        notes.append("adapter names / link speeds unknown (no full NetMonitor report stored yet); "
                     "measure_network_throughput fetches them.")
    for r in net["adapters"]:
        if (r["usage_pct"] or 0) >= BUSY_PCT:
            notes.append(f"adapter '{r['adapter']}' is at {r['usage_pct']}% of its link speed; "
                         "use measure_network_throughput for send/receive rates.")
    return net, notes


# ---- measure_network_throughput -------------------------------------------

async def _read_live(deps: Deps, dev: dict) -> tuple[int | None, dict[str, Adapter]]:
    try:
        body = (await deps.client.get_latest_data(dev["did"], dev["agentId"], NET_PLUGIN)).get(NET_PLUGIN) or {}
    except DeviceOnError as ex:
        raise ToolError(f"cannot read network data of device {dev['did']}: {ex}") from ex
    adapters = parse_adapters(body)
    full = any("sendThroughput" in a.values for a in adapters.values())
    return (snapshot_ts_ms(body) if full else None), adapters


def _stats(vals: list[float]) -> dict:
    return {"avg": _r(sum(vals) / len(vals)), "peak": _r(max(vals))} if vals else {"avg": None, "peak": None}


async def measure_network_throughput(
    deps: Deps, did: int, duration_sec: int = 20, progress: ProgressFn | None = None,
) -> dict:
    duration_sec = max(10, min(duration_sec, 120))
    dev = await get_device_checked(deps, did, require_plugin=NET_PLUGIN)
    require_online(dev, "measuring network throughput")

    base_ts, _ = await _read_live(deps, dev)
    try:
        resp = await deps.client.start_intermittent_report(
            dev["agentId"], NET_PLUGIN, REPORT_INTERVAL_SEC, duration_sec + 30)
    except DeviceOnError as ex:
        raise ToolError(f"could not request a live NetMonitor report: {ex}. The service account needs the "
                        "GetSensor permission on this device.") from ex
    if resp.get("result") is False:
        raise ToolError(f"DeviceOn refused the live NetMonitor report: {resp}")

    # Samples: one per fresh upload; identical consecutive readings (agent refresh ~6 s) count once.
    readings: list[dict[str, Adapter]] = []
    seen_ts: set[int] = set()
    last_key = None
    elapsed, steps = 0, max(1, duration_sec // REPORT_INTERVAL_SEC)
    for i in range(steps + 3):          # a few extra polls for the first upload to arrive
        await deps.sleep(REPORT_INTERVAL_SEC)
        elapsed += REPORT_INTERVAL_SEC
        ts, adapters = await _read_live(deps, dev)
        if ts is not None and (base_ts is None or ts > base_ts) and ts not in seen_ts:
            seen_ts.add(ts)
            key = tuple(sorted((bn, a.pct("sendThroughput"), a.pct("recvThroughput")) for bn, a in adapters.items()))
            if key != last_key:
                readings.append(adapters)
                last_key = key
        if progress:
            await progress(min(elapsed, duration_sec), duration_sec, f"{len(readings)} distinct readings")
        if readings and elapsed >= duration_sec:
            break

    result: dict = {"device": {"did": did, "name": dev.get("name")}, "duration_sec": duration_sec,
                    "uploads": len(seen_ts), "distinct_readings": len(readings), "notes": []}
    if not readings:
        result["adapters"] = []
        result["notes"].append("no fresh NetMonitor data arrived; check the agent's NetMonitor plugin and connectivity.")
        return result

    rows, hidden = [], 0
    latest = readings[-1]
    for bn, a in latest.items():
        series = [r[bn] for r in readings if bn in r]
        link = a.link_mbps
        send_pct = [v for s in series if (v := s.pct("sendThroughput")) is not None]
        recv_pct = [v for s in series if (v := s.pct("recvThroughput")) is not None]
        traffic = any(v >= IDLE_PCT for v in send_pct + recv_pct)
        if not (a.connected and (link or traffic)) or (a.virtual and not traffic):
            hidden += 1
            continue
        if link is not None:
            send = [p / 100 * link for p in send_pct]
            recv = [p / 100 * link for p in recv_pct]
            basis = "pct_of_link"
        else:   # unknown link speed: fall back to the byte counters (recv is unreliable on Windows)
            send = [v * 8 / 1e6 for s in series if (v := to_number(s.values.get("sendDataInterval"))) is not None]
            recv = [v * 8 / 1e6 for s in series if (v := to_number(s.values.get("recvDataInterval"))) is not None]
            basis = "byte_counters"
        total_pct = [s_ + r_ for s_, r_ in zip(send_pct, recv_pct)]
        rows.append({
            "adapter": a.name,
            "type": a.values.get("type"),
            "link_mbps": link,
            "send_mbps": _stats(send),
            "recv_mbps": _stats(recv),
            "peak_usage_pct": _r(max(total_pct), 4) if total_pct else None,
            "rate_basis": basis,
            "usage_sensor": usage_sensor(bn),
        })
    rows.sort(key=lambda r: (r["peak_usage_pct"] or 0, (r["recv_mbps"]["peak"] or 0) + (r["send_mbps"]["peak"] or 0)),
              reverse=True)
    hidden += max(0, len(rows) - MAX_ADAPTERS)
    result["adapters"] = rows[:MAX_ADAPTERS]
    if hidden:
        result["hidden_adapters"] = hidden

    notes = result["notes"]
    if len(readings) < 3:
        notes.append(f"only {len(readings)} distinct reading(s): the agent refreshes values about every 6 s; "
                     "use a longer duration_sec for a steadier average.")
    for r in result["adapters"]:
        if (r["peak_usage_pct"] or 0) >= BUSY_PCT:
            notes.append(f"adapter '{r['adapter']}' peaked at {r['peak_usage_pct']}% of its {r['link_mbps']} Mbps link: "
                         "the link is (nearly) saturated.")
        if r["rate_basis"] == "byte_counters":
            notes.append(f"adapter '{r['adapter']}' reports no usable link speed; its rates come from byte counters "
                         "(receive may read 0 on Windows).")
    notes.append("This is current traffic, not the maximum achievable speed; link_mbps is the negotiated adapter speed.")
    return result
