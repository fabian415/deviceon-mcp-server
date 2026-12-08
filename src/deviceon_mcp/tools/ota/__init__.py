"""Toolsets 'ota' (read-only) and 'ota_control' (start an install on one device).

'ota': which devices can be updated, what happened to past updates, whether a device is fit for an
update now, and why an update failed. Nothing there starts, schedules or aborts an OTA job.
'ota_control': request_ota_install (updates), request_app_install (new apps) and request_app_uninstall,
step 1 of 2 like every action; confirm_action starts the job.
No group installs, schedules or aborts.
"""

from __future__ import annotations

from typing import Annotated, Literal

from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from ...actions import register_action, request_annotations
from ...deps import Deps
from ...os_login import OS_PASSWORD_DOC, OS_USER_DOC
from . import apps, checks, images, install, status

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
        group: Annotated[str | None, Field(description="Device group name or gid; default: all your groups (max 50)")] = None,
    ) -> dict:
        """OTA installable devices for one package: online devices the server would offer it to.

        Server-side filter: agent tag matches, the version is not installed yet, no install of it running.
        Does not check disk space, protection or locks (use check_ota_readiness). Read-only.
        """
        return await status.list_installable_devices(deps, pkg_name, group_type, version, group)

    @mcp.tool(annotations=_ro("List installable apps"))
    async def list_installable_apps(
        did: Did,
        filter: Annotated[str | None, Field(description="Only apps whose title or id contains this text")] = None,
        limit: Annotated[int, Field(description="Max apps to return (1-200)")] = 100,
    ) -> dict:
        """Apps NOT yet installed on a device that its platform supports (the Portal's 'installable apps' tab
        of the App Store): app id, title, kind, company, description. Updates of installed software are in
        check_ota_readiness instead. Read-only.
        """
        return await apps.list_installable_apps(deps, did, filter, limit)

    @mcp.tool(annotations=_ro("List installed apps"))
    async def list_installed_apps(
        did: Did,
        filter: Annotated[str | None, Field(description="Only apps whose title or type contains this text")] = None,
    ) -> dict:
        """Software installed on a device through DeviceOn (the Portal's 'installed' tab): title, type, installed
        and latest version, whether an update exists and whether it can be uninstalled remotely. Read-only.
        """
        return await apps.list_installed_apps(deps, did, filter)

    @mcp.tool(annotations=_ro("List OS image packages"))
    async def list_os_image_packages(
        filter: Annotated[str | None, Field(description="Only packages whose name contains this text")] = None,
        platform: Annotated[str | None, Field(description="Only this image platform, e.g. 'jetson', 'rockchip'")] = None,
        limit: Annotated[int, Field(description="Max packages to return (1-200)")] = 50,
    ) -> dict:
        """OS image (OS upgrade) packages uploaded to the OTA repository, across all storages: title, package
        name, version, platform, upgrade path (base -> target version, e.g. L4T with JetPack alias), storage,
        upload date. The server-side list, the same as the Portal's 'OS Upgrade Packages' page; which devices
        accept a package is in list_ota_candidates(kind='image'). Read-only.
        """
        return await images.list_os_image_packages(deps, filter, platform, limit)

    @mcp.tool(annotations=_ro("Get OTA status"))
    async def get_ota_status(
        did: Did,
        history_days: Annotated[int, Field(description="How many days of OTA history to include (1-90)")] = 7,
        os_user: Annotated[str | None, Field(description=OS_USER_DOC)] = None,
        os_password: Annotated[str | None, Field(description=OS_PASSWORD_DOC)] = None,
    ) -> dict:
        """OTA status of one device: running updates with progress, OTA schedules, lock, and update history.

        History lists each OTA job (time, action, package, result, error, duration); last_failure is the
        newest failed or refused one. On a Linux device device.os_image is the installed OS image, read
        from /etc/OEMInfo.ini (version = OS_Distro + Officialbuild_Image_Version); use it, not the
        package_base_version of list_ota_candidates, to tell which image the device runs. Reading it needs the
        device's OS login: the user may be asked with a form; if os_image.needs_os_login, follow its next_step.
        Read-only.
        """
        return await status.get_ota_status(deps, did, history_days, os_user, os_password)

    @mcp.tool(annotations=_ro("Wait for OTA completion"))
    async def wait_for_ota_completion(
        did: Did,
        ctx: Context,
        pkg_name: Annotated[str | None, Field(description="Only this package (prefix match); default: any OTA job")] = None,
        timeout_sec: Annotated[int, Field(description="Max wait (30-3600). Image updates can take 30+ minutes.")] = 1800,
        poll_sec: Annotated[int, Field(description="Seconds between checks (5-120)")] = 15,
        os_user: Annotated[str | None, Field(description=OS_USER_DOC)] = None,
        os_password: Annotated[str | None, Field(description=OS_PASSWORD_DOC)] = None,
    ) -> dict:
        """Follow an OTA job on one device until it ends, then return the result. Use right after an install
        was started (confirm_action of request_ota_install, or the Portal) instead of asking the user to check
        back or polling get_ota_status.

        Blocks while the job downloads/installs (reports progress), tolerates the device going offline during
        an image update, and returns result success / failed / not_started / timeout with the job details.
        Jobs that ended up to 10 minutes before the call count too. Read-only.
        """
        async def progress(done: float, total: float, msg: str) -> None:
            await ctx.report_progress(done, total, msg)

        return await status.wait_for_ota_completion(deps, did, pkg_name, timeout_sec, poll_sec, progress,
                                                   os_user=os_user, os_password=os_password)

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


def register_control(mcp: FastMCP, deps: Deps) -> None:
    """Toolset 'ota_control': start an OTA install on one device, step 1 of 2 (confirm_action does it)."""
    register_action(deps, install.ACTION, "Install OTA package", install.execute)
    register_action(deps, apps.ACTION, "Install new app", apps.execute)
    register_action(deps, apps.UNINSTALL_ACTION, "Uninstall app", apps.execute_uninstall)

    @mcp.tool(annotations=request_annotations(deps, install.ACTION, "Request OTA install"))
    async def request_ota_install(
        did: Did,
        pkg_name: Annotated[str, Field(description="Full package name to install, from check_ota_readiness "
                                                   "(available_updates.updates[].pkg_name, or "
                                                   "available_updates.image.installable_packages[].pkg_name)")],
        reason: Annotated[str, Field(description="Short justification shown to the user")] = "",
        os_user: Annotated[str | None, Field(description=OS_USER_DOC)] = None,
        os_password: Annotated[str | None, Field(description=OS_PASSWORD_DOC)] = None,
    ) -> dict:
        """Prepare an OTA install (agent, app or OS image update) on ONE device. Does NOT install anything.

        Accepts only an update this device is known to need (newer version of installed software, the
        agent update, or an image package its agent validated), runs check_ota_readiness and refuses if
        it is blocked. Returns a confirm_token, a summary (version change, readiness) and warnings (image
        installs restart the device). Show them to the user and call confirm_action only after an
        explicit yes. Also use it to retry a failed update. After it starts, call wait_for_ota_completion.
        """
        return await install.request_ota_install(deps, did, pkg_name, reason, os_user, os_password)

    @mcp.tool(annotations=request_annotations(deps, apps.ACTION, "Request app install"))
    async def request_app_install(
        did: Did,
        app: Annotated[str, Field(description="App id ('app' from list_installable_apps) or its exact title")],
        version: Annotated[str | None, Field(description="Version to install; default: the newest")] = None,
        reason: Annotated[str, Field(description="Short justification shown to the user")] = "",
    ) -> dict:
        """Prepare installing a NEW app (not installed yet) on ONE device, like the Portal's App Store. Does NOT
        install anything.

        Accepts only an app list_installable_apps offers for this device, picks the newest version (or the one
        given), runs check_ota_readiness and refuses if it is blocked. Returns a confirm_token, a summary and
        warnings. Always needs the user's explicit yes before confirm_action (never auto-confirmed). After it
        starts, call wait_for_ota_completion. For updating installed software use request_ota_install.
        """
        return await apps.request_app_install(deps, did, app, version, reason)

    @mcp.tool(annotations=request_annotations(deps, apps.UNINSTALL_ACTION, "Request app uninstall"))
    async def request_app_uninstall(
        did: Did,
        app: Annotated[str, Field(description="Title or type of the app, from list_installed_apps")],
        reason: Annotated[str, Field(description="Short justification shown to the user")] = "",
    ) -> dict:
        """Prepare uninstalling an app that DeviceOn installed on ONE device, like the Portal's uninstall button.
        Does NOT uninstall anything.

        Accepts only installed software marked removable (never the DeviceOn agent), refuses if the device is
        offline, locked or busy with an OTA job. Returns a confirm_token, a summary and a warning. Always needs
        the user's explicit yes before confirm_action (never auto-confirmed). After it starts, call
        wait_for_ota_completion.
        """
        return await apps.request_app_uninstall(deps, did, app, reason)
