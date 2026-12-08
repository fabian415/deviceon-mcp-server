"""Start an OTA install on ONE device (agent, app or OS image package), two-step like every action.

request_ota_install resolves the package to what the Portal itself would send, runs the readiness
check, and returns a confirm token. confirm_action then re-checks the device and calls
POST /upgradecontrol/upgrader with {agentIds: [one], pkgName, stgId, pkgOwnerId}, the same request
as the Portal's device page (WebApp DeviceDetail / DeviceUpgrade / DeviceList). The server answers
whether it accepted the job; download and deploy then run on the agent (follow with get_ota_status).

Only packages this device is known to need are accepted, so a typo or a package for another platform
cannot be pushed:
- image: one of the device's upgradeimg packages (validated as installable by its agent);
- app / agent: installed software with a newer version (packagecontrol/device/packages/install),
  or the agent package from /v1/devices/upgrade-info (the Portal's 'upgrade agent' button).
A retry after a failure is the same request: the old version is still installed, so the package is
still offered. Group installs are deliberately not supported.
"""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp.exceptions import ToolError

from ...actions import issue_action
from ...client import DeviceOnError
from ...deps import Deps
from ..common.devices import agent_id, device_ref, get_device_checked, require_online
from . import codes
from .checks import check_ota_readiness
from ...os_login import remember
from .device_image import read_os_image
from .status import RUNNING, _AGENT_TYPE, list_entry

ACTION = "ota_install"

_KIND_WARNINGS = {
    "agent": "Updates the DeviceOn agent: the agent restarts and the device shows offline for a short while; "
             "other remote operations are unavailable until it reconnects.",
    "app": "Runs the package installer on the device; the application may close or restart during the update.",
    "image": "INSTALLS A NEW OS IMAGE: the device restarts into the new system. Keep it powered and connected "
             "until get_ota_status shows success; a power loss during the switch can leave it unbootable. "
             "Data outside the persistent partitions may be replaced.",
}


async def _resolve(deps: Deps, dev: dict, pkg_name: str) -> dict:
    """Find the package among what this device can install -> {kind, stg_id, pkg_owner_id, from, to, ...}."""
    aid = agent_id(dev)
    offered: list[str] = []

    entry = await list_entry(deps, dev)
    img = entry.get("upgradeimg") if isinstance(entry.get("upgradeimg"), dict) else None
    for p in (img or {}).get("packages") or []:
        if not isinstance(p, dict):
            continue
        offered.append(p.get("pkgName"))
        if p.get("pkgName") == pkg_name:
            os_image = await read_os_image(deps, dev, retry="request_ota_install") or {}
            return {"kind": "image", "os_image_error": os_image if os_image.get("error") else None, "stg_id": p.get("stgId"), "pkg_owner_id": p.get("pkgOwnerId", 0),
                    "from_version": (os_image or {}).get("version") or img.get("current_version") or None,
                    "to_version": p.get("target_version") or p.get("pkgVersion"),
                    "verified_package": p.get("isVerified")}

    try:
        items = await deps.client.ota_device_packages(aid)
    except DeviceOnError:
        items = []
    for p in items:
        if p.get("versionIsMax") is False:
            offered.append(p.get("pkgName"))
        if p.get("pkgName") != pkg_name:
            continue
        if p.get("versionIsMax") is not False:
            raise ToolError(f"'{pkg_name}' is the newest version and is already installed on this device.")
        ptype = p.get("pkgType") or ""
        is_agent = bool(_AGENT_TYPE.match(ptype) or _AGENT_TYPE.match(p.get("installedPkgName") or ""))
        return {"kind": "agent" if is_agent else "app", "stg_id": p.get("storageId"),
                "pkg_owner_id": p.get("pkgOwnerId", 0), "title": p.get("title") or ptype,
                "from_version": p.get("pkgVersion"), "to_version": p.get("versionMaxNum")}

    try:
        agent = await deps.client.ota_agent_upgrade_info(aid)
    except DeviceOnError:
        agent = {}
    if agent.get("pkgName"):
        offered.append(agent["pkgName"])
        if agent["pkgName"] == pkg_name:
            return {"kind": "agent", "stg_id": agent.get("stgId"), "pkg_owner_id": 0, "title": "DeviceOn agent",
                    "from_version": dev.get("version"), "to_version": agent.get("pkgVersion")}

    names = sorted({n for n in offered if n})
    raise ToolError(f"'{pkg_name}' is not an update this device can install. "
                    + (f"Available: {', '.join(names)}." if names else
                       "No update is available for it (see check_ota_readiness / list_ota_candidates)."))


async def request_ota_install(deps: Deps, did: int, pkg_name: str, reason: str = "",
                              os_user: str | None = None, os_password: str | None = None) -> dict:
    pkg_name = (pkg_name or "").strip()
    if not pkg_name:
        raise ToolError("pkg_name is required: the full package name from check_ota_readiness "
                        "(available_updates.updates[].pkg_name or image.installable_packages[].pkg_name).")
    dev = await get_device_checked(deps, did)
    require_online(dev, "an OTA install")
    remember(deps, agent_id(dev), os_user, os_password)
    pkg = await _resolve(deps, dev, pkg_name)
    if pkg["stg_id"] is None:
        raise ToolError(f"the server did not report which storage holds '{pkg_name}'; install it from the Portal.")

    readiness = await check_ota_readiness(deps, did, pkg_name)
    if readiness["verdict"] == "blocked":
        problems = [f"{c['check']}: {c['detail']}" + (f" (fix: {c['fix']})" if c.get("fix") else "")
                    for c in readiness["checks"] if c["status"] == "block"]
        raise ToolError("OTA install refused, the readiness check is blocked: " + "; ".join(problems))

    warnings = [_KIND_WARNINGS[pkg["kind"]]]
    warnings += [f"{c['check']}: {c['detail']}" + (f" (fix: {c['fix']})" if c.get("fix") else "")
                 for c in readiness["checks"] if c["status"] == "warn"]
    if pkg["kind"] == "image" and pkg.get("verified_package") is False:
        warnings.append("this image package is not marked verified in the repository.")

    summary: dict[str, Any] = {
        "device": {**device_ref(dev), "os": dev.get("ostype"), "agent_version": dev.get("version")},
        "package": pkg_name,
        "kind": pkg["kind"],
        "update": f"{pkg.get('title') or pkg['kind']} {pkg.get('from_version') or '?'} -> {pkg.get('to_version') or '?'}",
        "readiness": readiness["verdict"],
        "reason": reason or None,
    }
    if pkg.get("os_image_error"):
        summary["installed_image"] = pkg["os_image_error"]   # current version unknown (e.g. needs_os_login)
    params = {"did": did, "agent_id": agent_id(dev), "pkg_name": pkg_name, "stg_id": pkg["stg_id"],
              "pkg_owner_id": pkg["pkg_owner_id"], "kind": pkg["kind"]}
    # Image installs and anything the readiness check warned about always need an explicit yes.
    auto_ok = pkg["kind"] != "image" and readiness["verdict"] == "ready"
    return await issue_action(deps, ACTION, params, summary, warnings, auto_ok=auto_ok)


async def recheck(deps: Deps, params: dict) -> dict:
    """Conditions may have changed since the request: check what the server would refuse anyway, plus a
    job that started meanwhile. -> the current device."""
    dev = await get_device_checked(deps, params["did"])
    if agent_id(dev) != params["agent_id"]:
        raise ToolError("the device id now belongs to another agent; nothing was sent.")
    require_online(dev, "an OTA install")
    if dev.get("lock") not in (None, "", codes.NONE_LOCK):
        raise ToolError(f"the device is locked ({dev.get('lock')}); nothing was sent.")
    try:
        running = [s.get("pkgName") for s in await deps.client.ota_install_status(params["agent_id"])
                   if s.get("statusCode") in RUNNING]
    except DeviceOnError:
        running = []
    if running:
        raise ToolError(f"an OTA job started meanwhile ({', '.join(map(str, running))}); nothing was sent.")
    return dev


def accepted_or_rejected(dev: dict, rows: list[dict], aid: str, package: str, started_next: str) -> dict:
    row = next((r for r in rows if r.get("agentId") == aid), rows[0] if rows else {})
    code = row.get("errorCode")
    if code == "SUCCESS":
        return {"status": "started", "device": device_ref(dev), "package": package, "next_step": started_next}
    err = codes.lookup(code) or {"name": code, "message": row.get("oprtRetMsg")}
    return {"status": "rejected", "device": device_ref(dev), "package": package,
            "error": {**err, "server_message": row.get("oprtRetMsg")}, **codes.explain(code),
            "next_step": "Nothing was installed. Fix the cause above, then request the install again."}


async def execute(deps: Deps, params: dict) -> dict:
    dev = await recheck(deps, params)
    try:
        rows = await deps.client.ota_install(params["agent_id"], params["pkg_name"], params["stg_id"],
                                             params["pkg_owner_id"])
    except DeviceOnError as ex:
        raise ToolError(f"the server refused the OTA request: {ex}") from ex
    kind = params["kind"]
    nxt = ("The server accepted the job; the agent now downloads and installs it"
           + ("; the device will restart and can stay offline for up to an hour (first boot of the new image)." if kind == "image"
              else "." if kind == "app" else "; the agent restarts at the end.")
           + f" Now call wait_for_ota_completion(did={params['did']}, pkg_name='{params['pkg_name']}') "
             "to follow it to the end and report the result; do not ask the user to check back.")
    return accepted_or_rejected(dev, rows, params["agent_id"], params["pkg_name"], nxt)
