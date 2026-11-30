"""Metric tools: periodic-spike analysis over history, and current readings."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from mcp.server.fastmcp.exceptions import ToolError

from ...analysis import analyze_periodicity
from ...client import DeviceOnError
from ...deps import Deps
from ...senml import entries_to_dict, flatten_sensors, snapshot_ts_ms, to_number
from ..common.devices import _plugin_names, get_device_checked

CPU_PLUGIN = "ProcessMonitor"
CPU_SENSOR = "/System Monitor Info/CPU Usage"
MEM_TOTAL_SENSOR = "/System Monitor Info/totalPhysMemKB"
MEM_AVAIL_SENSOR = "/System Monitor Info/availPhysMemKB"
MEM_USAGE_SENSOR = "/System Monitor Info/usagePhysMem"  # percent, stored in history like CPU Usage
HIST_MAX_SAMPLES = 10_000  # DeviceOn histdata caps `amount` at 10000

# HDDMonitor auto-report (verified on Windows and Ubuntu agents, 2026-11-25):
#   "DiskInfo":    [{"bn": "Disk C:", "e": [{"n": "Total Disk Space", "v": MB}, {"n": "Free Disk Space", "v": MB}]}]
#   "hddInfoList": [{"bn": "Disk0", "e": [{"n": "health", "v": %}, {"n": "hddTemp", "v": °C}]}]
# Linux volume names are escaped: "Disk @2Fdev@2Fnvme0n1p1" = /dev/nvme0n1p1. The sensorId keeps
# the escaped form (HDDMonitor:/DiskInfo/Disk @2Fdev@2Fnvme0n1p1/Free Disk Space); it has history.
DISK_PLUGIN = "HDDMonitor"
DISK_TOTAL = "Total Disk Space"
DISK_FREE = "Free Disk Space"
LOW_DISK_USED_PCT = 90.0
LOW_DISK_FREE_MB = 5 * 1024
LOW_HEALTH_PCT = 30

# Plugins that typically carry hardware temperatures (SUSI / hardware monitor).
_TEMP_PLUGIN_HINTS = ("susi", "hwm", "hardware", "thermal", "temperature")


async def find_temperatures(deps: Deps, dev: dict) -> tuple[str | None, dict[str, float]]:
    """Return (plugin, {sensorId: value}) of temperature readings, or (None, {})."""
    did, agent_id = dev["did"], dev["agentId"]
    s = deps.settings
    if s.temp_plugin and s.temp_sensor:
        data = await deps.client.get_latest_data(did, agent_id, s.temp_plugin, s.temp_sensor)
        flat = flatten_sensors(data.get(s.temp_plugin) or {})
        vals = {k: v for k, v in ((k, to_number(v)) for k, v in flat.items()) if v is not None}
        return s.temp_plugin, vals

    candidates = [p for p in _plugin_names(dev) if any(h in p.lower() for h in _TEMP_PLUGIN_HINTS)]
    for plugin in candidates:
        try:
            data = await deps.client.get_latest_data(did, agent_id, plugin)
        except DeviceOnError:
            continue
        flat = flatten_sensors(data.get(plugin) or {})
        temps = {
            k: n
            for k, v in flat.items()
            if "temp" in k.lower() and (n := to_number(v)) is not None
        }
        if temps:
            return plugin, temps
    return None, {}


def _unescape(name: str) -> str:
    return re.sub(r"@([0-9A-Fa-f]{2})", lambda m: chr(int(m.group(1), 16)), name)


def parse_disks(body: dict) -> tuple[list[dict], list[dict]]:
    """(volumes, drives) from an HDDMonitor payload. Volumes carry the sensor to alert on."""
    volumes: list[dict] = []
    for item in body.get("DiskInfo") or []:
        if not isinstance(item, dict) or not item.get("bn"):
            continue
        bn = str(item["bn"])
        vals = entries_to_dict(item.get("e"))
        total, free = to_number(vals.get(DISK_TOTAL)), to_number(vals.get(DISK_FREE))
        if total is None:
            continue
        name = _unescape(bn)
        volumes.append({
            "volume": name[5:] if name.startswith("Disk ") else name,
            "total_mb": round(total),
            "free_mb": round(free) if free is not None else None,
            "used_pct": round((1 - free / total) * 100, 1) if free is not None and total > 0 else None,
            "free_sensor": f"{DISK_PLUGIN}:/DiskInfo/{bn}/{DISK_FREE}",
        })
    drives: list[dict] = []
    for item in body.get("hddInfoList") or []:
        if not isinstance(item, dict) or not item.get("bn"):
            continue
        vals = entries_to_dict(item.get("e"))
        temp = to_number(vals.get("hddTemp"))
        drives.append({
            "drive": str(item["bn"]),
            "health_pct": to_number(vals.get("health")),
            "temp_c": temp if temp else None,  # 0 = drive does not report a temperature
        })
    return volumes, drives


def disk_notes(volumes: list[dict], drives: list[dict]) -> list[str]:
    notes = []
    for v in volumes:
        used, free = v["used_pct"], v["free_mb"]
        if used is None or free is None:
            continue
        if used >= LOW_DISK_USED_PCT or (free < LOW_DISK_FREE_MB and v["total_mb"] >= 4 * LOW_DISK_FREE_MB):
            notes.append(f"volume {v['volume']} is {used}% full ({free} MB free). To be alerted before it fills up: "
                         f"request_set_alert_rule(sensor='{v['free_sensor']}', below=<MB>).")
    for d in drives:
        h = d.get("health_pct")
        if h is not None and h <= LOW_HEALTH_PCT:
            notes.append(f"drive {d['drive']} health is {h:g}% (remaining life reported by the drive); plan a replacement.")
    return notes


async def get_disks(deps: Deps, dev: dict) -> tuple[dict | None, list[str]]:
    """Disk space per volume and drive health from the HDDMonitor auto-report: (disks, notes)."""
    try:
        data = await deps.client.get_latest_data(dev["did"], dev["agentId"], DISK_PLUGIN, source="autoreport")
    except DeviceOnError as ex:
        return None, [f"disk info unavailable: {ex}"]
    body = data.get(DISK_PLUGIN) or {}
    volumes, drives = parse_disks(body)
    if not volumes and not drives:
        return None, ["HDDMonitor reported no disk data."]
    disks: dict = {"volumes": volumes, "drives": drives}
    ts = snapshot_ts_ms(body)
    if ts:
        disks["data_age_sec"] = max(0, round((deps.now_ms() - ts) / 1000))
    return disks, disk_notes(volumes, drives)


def _pick_cpu_temp(temps: dict[str, float]) -> str | None:
    for k in temps:
        if "cpu" in k.lower():
            return k
    return next(iter(temps), None)


async def resolve_sensor(deps: Deps, dev: dict, sensor: str) -> tuple[str, str]:
    """Map 'cpu' / 'memory' / 'temperature' / '<plugin>:<sensorId>' to (plugin, sensorId)."""
    key = sensor.strip()
    if key.lower() == "cpu":
        return CPU_PLUGIN, CPU_SENSOR
    if key.lower() in ("memory", "mem"):
        return CPU_PLUGIN, MEM_USAGE_SENSOR
    if key.lower() in ("temperature", "temp"):
        plugin, temps = await find_temperatures(deps, dev)
        chosen = _pick_cpu_temp(temps)
        if not plugin or not chosen:
            raise ToolError(
                "no temperature sensor found on this device (needs a SUSI / hardware-monitor plugin; "
                "VMs usually have none). Use sensor='cpu' instead."
            )
        return plugin, chosen
    if ":" in key:
        plugin, sensor_id = key.split(":", 1)
        if not sensor_id.startswith("/"):
            raise ToolError("sensorId must start with '/', e.g. 'ProcessMonitor:/System Monitor Info/CPU Usage'")
        return plugin, sensor_id
    raise ToolError("sensor must be 'cpu', 'memory', 'temperature', or '<plugin>:<sensorId>'")


async def analyze_metric_periodicity(
    deps: Deps,
    did: int,
    sensor: str = "cpu",
    window_min: int = 30,
    min_amplitude: float = 20.0,
) -> dict:
    window_min = max(5, min(window_min, 1440))
    dev = await get_device_checked(deps, did)
    plugin, sensor_id = await resolve_sensor(deps, dev, sensor)

    now_ms = deps.now_ms()
    end = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
    begin = end - timedelta(minutes=window_min)
    try:
        # newest first: if the window holds more than HIST_MAX_SAMPLES, the OLDEST samples
        # are the ones dropped (analyze_periodicity re-sorts by time anyway).
        items = await deps.client.get_hist_data(
            did, dev["agentId"], plugin, sensor_id, begin, end, amount=HIST_MAX_SAMPLES, order="desc"
        )
    except DeviceOnError as ex:
        raise ToolError(
            f"cannot read history for {plugin}:{sensor_id}: {ex}. "
            "Make sure the sensor is enabled for history storage on this device."
        ) from ex

    points = []
    for it in items:
        if it.get("sensorId") not in (None, sensor_id):
            continue
        v, ts = to_number(it.get("v")), it.get("ts")
        if v is not None and isinstance(ts, (int, float)):
            points.append((int(ts), v))

    result = analyze_periodicity(points, now_ms, window_min * 60_000, min_amplitude=min_amplitude)
    result = {
        "device": {"did": did, "name": dev.get("name"), "connected": dev.get("connected")},
        "sensor": f"{plugin}:{sensor_id}",
        "window_min": window_min,
        **result,
    }
    if len(items) >= HIST_MAX_SAMPLES:
        result["notes"].append(
            f"history capped at the newest {HIST_MAX_SAMPLES} samples; the start of the window is not covered. "
            "Use a smaller window_min for full coverage."
        )
    if not dev.get("connected"):
        result["notes"].append("device is currently offline.")
    if result.get("periodic"):
        is_mem = plugin == CPU_PLUGIN and "PhysMem" in sensor_id
        result["next_step_hint"] = (
            f"Call capture_top_processes with metric='{'memory' if is_mem else 'cpu'}' and "
            "duration_sec >= period_sec so the capture spans a spike."
        )
    return result


async def get_current_metrics(deps: Deps, did: int) -> dict:
    dev = await get_device_checked(deps, did)
    out: dict = {
        "device": {"did": did, "name": dev.get("name"), "connected": dev.get("connected")},
        "cpu_usage_pct": None,
        "memory": None,
        "temperatures": None,
        "disks": None,
        "network": None,
        "notes": [],
    }
    if CPU_PLUGIN in _plugin_names(dev):
        try:
            # Periodic auto-report copy: the live copy may be a stale leftover of an
            # earlier intermittent report.
            data = await deps.client.get_latest_data(did, dev["agentId"], CPU_PLUGIN, source="autoreport")
            flat = flatten_sensors(data.get(CPU_PLUGIN) or {})
            out["cpu_usage_pct"] = to_number(flat.get(CPU_SENSOR))
            total, avail = to_number(flat.get(MEM_TOTAL_SENSOR)), to_number(flat.get(MEM_AVAIL_SENSOR))
            if total and avail is not None:
                out["memory"] = {
                    "total_mb": round(total / 1024),
                    "available_mb": round(avail / 1024),
                    "used_pct": round((1 - avail / total) * 100, 1),
                }
        except DeviceOnError as ex:
            out["notes"].append(f"cpu/memory unavailable: {ex}")
    else:
        out["notes"].append("no ProcessMonitor plugin: cpu/memory unavailable.")

    try:
        plugin, temps = await find_temperatures(deps, dev)
    except DeviceOnError as ex:
        plugin, temps = None, {}
        out["notes"].append(f"temperature lookup failed: {ex}")
    if temps:
        out["temperatures"] = {"plugin": plugin, "readings_c": dict(list(temps.items())[:10])}
    else:
        out["notes"].append("no temperature sensor found (needs SUSI / hardware-monitor plugin).")

    # An offline device lists no plugins, but its last auto-report is still stored.
    if DISK_PLUGIN in _plugin_names(dev) or not dev.get("connected"):
        out["disks"], notes = await get_disks(deps, dev)
        out["notes"].extend(notes)
    else:
        out["notes"].append("no HDDMonitor plugin: disk space unavailable.")

    from .network import NET_PLUGIN, get_network  # local import: network imports helpers from this module
    if NET_PLUGIN in _plugin_names(dev) or not dev.get("connected"):
        out["network"], notes = await get_network(deps, dev)
        out["notes"].extend(notes)
    else:
        out["notes"].append("no NetMonitor plugin: network usage unavailable.")
    if not dev.get("connected"):
        out["notes"].append("device is offline; values are the last reported ones.")
    return out
