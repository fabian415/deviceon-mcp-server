"""Toolset 'rules': threshold alert rules evaluated by the agent's RuleEngine plugin.

Writes are two-step like every other state change (request_* -> confirm_action) and are
always scoped to ONE device: the shared-rule edit (PUT) and the apply-to-group (PATCH) APIs
are deliberately not exposed, so one confirmation never changes alerts on other devices.
"""

from __future__ import annotations

from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from ...actions import register_action, request_annotations
from ...deps import Deps
from . import engine

Did = Annotated[int, Field(description="Device id (did) from list_devices")]
Reason = Annotated[str, Field(description="Short justification shown to the user")]


def register(mcp: FastMCP, deps: Deps) -> None:
    register_action(deps, engine.SET_ACTION, "Set alert rule", engine.execute_set)
    register_action(deps, engine.DELETE_ACTION, "Delete alert rule", engine.execute_delete)

    @mcp.tool(annotations=ToolAnnotations(title="List alert rules", readOnlyHint=True, openWorldHint=False))
    async def list_alert_rules(did: Did) -> dict:
        """List the threshold alert rules (DeviceOn Rule Engine) in effect on one device.

        Each rule watches one sensor and raises a DeviceOn event / notification when the value
        stays above or below a threshold, e.g. 'ProcessMonitor:/System Monitor Info/usagePhysMem
        > 85 % for 10 s'. Returns rule_id, sensor, condition, enabled, notice interval, message and
        any automatic action. Read-only.
        """
        return await engine.list_alert_rules(deps, did)

    @mcp.tool(annotations=request_annotations(deps, engine.SET_ACTION, "Request set alert rule"))
    async def request_set_alert_rule(
        did: Did,
        sensor: Annotated[str, Field(description="'cpu' (CPU usage %), 'memory' (physical memory usage %), 'temperature', "
                                                 "or '<plugin>:<sensorId>' e.g. 'HDDMonitor:/DiskInfo/Disk C:/Free Disk Space' (MB; "
                                                 "use with 'below'; get_current_metrics lists each volume's free_sensor) or "
                                                 "'HDDMonitor:/hddInfoList/Disk0/health' (list_alert_rules shows sensors in this form)")],
        above: Annotated[float | None, Field(description="Alert when the value goes ABOVE this, e.g. 85 for 'memory over 85%'")] = None,
        below: Annotated[float | None, Field(description="Alert when the value goes BELOW this. With 'above' too: alert outside [below, above]")] = None,
        lasting_sec: Annotated[int, Field(description="How long the breach must last before alerting (10-3600 s)")] = 10,
        notice_interval_sec: Annotated[int, Field(description="Minimum time between repeated alerts while it lasts (60-3600 s)")] = 60,
        message: Annotated[str, Field(description="Optional text included in the alert (max 200 chars)")] = "",
        enabled: Annotated[bool, Field(description="false = save the rule but keep it switched off (also use this to disable an existing rule)")] = True,
        unit: Annotated[str | None, Field(description="Unit shown in the Portal; default '%' for cpu/memory, 'MB' for disk space, else kept from the existing rule")] = None,
        reason: Reason = "",
    ) -> dict:
        """Prepare creating or changing a threshold alert on one device's sensor. Does NOT change anything yet.

        Use for requests like 'alert me when memory is over 85%', 'warn if CPU stays above 90%' or
        'tell me when drive C: has less than 5 GB free' (free_sensor from get_current_metrics, below=5120).
        Checks the device can evaluate rules and the sensor exists and is numeric, shows the current
        value and the rule it replaces (one rule per sensor per device), and returns a confirm_token.
        Call confirm_action only after the user agrees. Affects this device only.
        """
        return await engine.request_set_alert_rule(deps, did, sensor, above, below, lasting_sec, notice_interval_sec,
                                                   message, enabled, unit, reason)

    @mcp.tool(annotations=request_annotations(deps, engine.DELETE_ACTION, "Request delete alert rule"))
    async def request_delete_alert_rule(
        did: Did,
        rule_id: Annotated[int, Field(description="rule_id from list_alert_rules")],
        reason: Reason = "",
    ) -> dict:
        """Prepare removing a threshold alert rule from one device. Does NOT delete anything yet.

        Other devices that share the same rule keep it. To pause an alert instead, use
        request_set_alert_rule with enabled=false. Call confirm_action only after the user agrees.
        """
        return await engine.request_delete_alert_rule(deps, did, rule_id, reason)
