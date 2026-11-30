"""Toolset 'logs': read device event logs (read-only, fixed queries)."""

from __future__ import annotations

from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from ...deps import Deps
from . import eventlog, events, shutdown

Did = Annotated[int, Field(description="Device id (did) from list_devices")]


def register(mcp: FastMCP, deps: Deps) -> None:
    @mcp.tool(annotations=ToolAnnotations(title="Fetch device log", readOnlyHint=True, openWorldHint=False))
    async def fetch_device_log(
        did: Annotated[int, Field(description="Device id (did) from list_devices")],
        log_name: Annotated[str, Field(description="Windows event log, e.g. 'System', 'Application', 'Security', "
                                                   "'Windows PowerShell' (get_device_capabilities lists the common ones)")] = "System",
        since_minutes: Annotated[int, Field(description="How far back to look, in minutes (1-10080)")] = 60,
        level: Annotated[Literal["critical", "error", "warning", "information", "verbose", "any"],
                         Field(description="Minimum severity: 'warning' returns critical+error+warning")] = "warning",
        contains: Annotated[str | None, Field(description="Only events whose message contains this text (case-insensitive)")] = None,
        max_events: Annotated[int, Field(description="Max events to return, newest first (1-100)")] = 50,
        source: Annotated[Literal["terminal", "devlog"], Field(
            description="'terminal' (default): fast query on the device. 'devlog': DeviceOn's Device Log upload "
                        "(slower; needs the portal's Device Log storage to work)")] = "terminal",
    ) -> dict:
        """Read recent events from a Windows device's event log, filtered on the device.

        Use it to find crashes, service failures, driver/disk errors or application errors
        around the time a problem was reported. Returns time, level, event id, source and a
        shortened message per event. Read-only.
        """
        return await eventlog.fetch_device_log(deps, did, log_name, since_minutes, level, contains, max_events, source)

    @mcp.tool(annotations=ToolAnnotations(title="List device events", readOnlyHint=True, openWorldHint=False))
    async def list_device_events(
        did: Did,
        since_minutes: Annotated[int, Field(description="How far back to look, in minutes (1-10080)")] = 60,
        level: Annotated[Literal["error", "warning", "information", "any"],
                         Field(description="Minimum severity: 'warning' returns error+warning")] = "any",
        category: Annotated[Literal[events.CATEGORIES + ("any",)],  # type: ignore[valid-type]
                            Field(description="'threshold' = alert rules firing / clearing; 'device' = connect, "
                                              "disconnect, agent events; 'power', 'remote_control', 'protection', "
                                              "'recovery', 'ota', ... or 'any'")] = "any",
        contains: Annotated[str | None, Field(description="Only events whose message contains this text (case-insensitive)")] = None,
        max_events: Annotated[int, Field(description="Max events to return, newest first (1-100)")] = 50,
    ) -> dict:
        """List DeviceOn's event history for one device: threshold alerts, connect/disconnect, power, remote actions.

        These are the Portal's Event page entries, not the Windows event log (use fetch_device_log
        for that). Use it to check whether an alert rule fired (category='threshold'; details show
        sensor, value and the threshold), when a device went offline, or what was done to it. Returns
        time, severity, category, subtype, message and parsed details, newest first. Read-only.
        """
        return await events.list_device_events(deps, did, since_minutes, level, category, contains, max_events)

    @mcp.tool(annotations=ToolAnnotations(title="Analyze last shutdown", readOnlyHint=True, openWorldHint=False))
    async def analyze_last_shutdown(
        did: Did,
        lookback_hours: Annotated[int, Field(description="How far back to read the event logs (1-168). Must cover the shutdown.")] = 24,
    ) -> dict:
        """Explain why a Windows device went down (shutdown, crash or power loss), after it is back online.

        Use right after a device was woken up / restarted (e.g. after wait_for_device_online).
        Reads the shutdown-related System events, Application warnings/errors and current top
        memory users on the device, plus DeviceOn's memory/CPU history before it went offline.
        Returns previous_shutdown.kind (initiated / unexpected / bugcheck / forced_power_button /
        clean_unknown / unknown), who initiated it, suspects with evidence, findings and
        suggested_fixes. Read-only (~5-20 s).
        """
        return await shutdown.analyze_last_shutdown(deps, did, lookback_hours)
