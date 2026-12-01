"""Toolset 'ota': read-only OTA (over-the-air update) tools.

Which devices can be updated, what happened to past updates, whether a device is fit for an update
now, and why an update failed. Nothing here starts, schedules or aborts an OTA job.
"""

from __future__ import annotations

from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from ...deps import Deps
from . import checks, status

Did = Annotated[int, Field(description="Device id (did) from list_devices")]
PkgName = Annotated[str | None, Field(description="Full OTA package name, e.g. as list_ota_candidates shows it "
                                                  "('<type>-<version>...')")]


def _ro(title: str) -> ToolAnnotations:
    return ToolAnnotations(title=title, readOnlyHint=True, openWorldHint=False)


def register(mcp: FastMCP, deps: Deps) -> None:
    @mcp.tool(annotations=_ro("List OTA update candidates"))
    async def list_ota_candidates(
        filter: Annotated[str | None, Field(description="Only devices whose name contains this text")] = None,
        kind: Annotated[Literal["any", "agent", "app", "image"],
                        Field(description="'agent' = newer DeviceOn agent, 'app' = app update, 'image' = OS image "
                                          "packages the device validated as installable, 'any'")] = "any",
        online_only: Annotated[bool, Field(description="Only devices that are connected now")] = False,
        limit: Annotated[int, Field(description="Max devices to return (1-100)")] = 50,
    ) -> dict:
        """OTA update candidates: which devices have an agent, app or OS image update available.

        Returns, per device, the available updates (for images: current version, validated packages with
        target version) and any lock that would block an update. Read-only.
        """
        return await status.list_ota_candidates(deps, filter, kind, online_only, limit)

    @mcp.tool(annotations=_ro("List devices that can install a package"))
    async def list_installable_devices(
        pkg_name: PkgName = None,
        group_type: Annotated[str | None, Field(description="Package type (instead of pkg_name), with version")] = None,
        version: Annotated[str | None, Field(description="Package version, with group_type")] = None,
        group: Annotated[str | None, Field(description="Device group name or gid; default: all your groups (max 10)")] = None,
    ) -> dict:
        """OTA installable devices for one package: online devices the server would offer it to.

        Server-side filter: agent tag matches, the version is not installed yet, no install of it running.
        Does not check disk space, protection or locks (use check_ota_readiness). Read-only.
        """
        return await status.list_installable_devices(deps, pkg_name, group_type, version, group)

    @mcp.tool(annotations=_ro("Get OTA status"))
    async def get_ota_status(
        did: Did,
        history_days: Annotated[int, Field(description="How many days of OTA history to include (1-90)")] = 7,
    ) -> dict:
        """OTA status of one device: running updates with progress, OTA schedules, lock, and update history.

        History lists each OTA job (time, action, package, result, error, duration); last_failure is the
        newest failed or refused one. Read-only.
        """
        return await status.get_ota_status(deps, did, history_days)

    @mcp.tool(annotations=_ro("Get OTA job result"))
    async def get_ota_batch_result(
        session_id: Annotated[int, Field(description="OTA job id (session_id from get_ota_status history)")],
        failed_only: Annotated[bool, Field(description="True: failed devices; false: succeeded devices")] = True,
        limit: Annotated[int, Field(description="Max devices to return (1-100)")] = 50,
    ) -> dict:
        """OTA job result across devices: which devices of one OTA job failed (or succeeded) and why.

        Groups failures by reason, so a package or storage problem (same reason everywhere) stands out
        from device problems. Read-only.
        """
        return await status.get_ota_batch_result(deps, session_id, failed_only, limit)

    @mcp.tool(annotations=_ro("Check OTA readiness"))
    async def check_ota_readiness(did: Did, pkg_name: PkgName = None) -> dict:
        """OTA pre-check: is this device fit for an update right now? Run it before every OTA.

        Checks what the server would refuse (offline, protected, locked, job running) plus what nobody
        checks: free disk space, drive health, CPU/memory load, unstable connection, recent OTA failures,
        and with pkg_name whether the server offers that package to this device. Returns verdict
        ready / warn / blocked with a fix for each problem. Read-only (~2-5 s).
        """
        return await checks.check_ota_readiness(deps, did, pkg_name)

    @mcp.tool(annotations=_ro("Diagnose OTA failure"))
    async def diagnose_ota_failure(
        did: Did,
        days: Annotated[int, Field(description="How far back to look for the failure (1-90 days)")] = 30,
        pkg_name: Annotated[str | None, Field(description="Only failures of this package (prefix match)")] = None,
    ) -> dict:
        """OTA failure diagnosis: why the latest update on this device failed and how to fix it.

        Finds the newest failed or refused OTA, decodes the exact error (download, disk space, package,
        compatibility, installer, rollback, precondition ...), gathers current evidence (disk space,
        protection, lock, disconnects around the failure) and returns remediation steps. Read-only.
        """
        return await checks.diagnose_ota_failure(deps, did, days, pkg_name)
