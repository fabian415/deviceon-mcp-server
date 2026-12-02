"""New app installs on ONE device: what the device can install, and installing it (two-step).

Same data and request as the Portal (WebApp DeviceDetail 'installable apps' tab -> AppDetailInfomation):
- list:    GET /packagecontrol/package/installable/brick?agentId= = apps the device's platform supports
           that it has not installed (one per groupType);
- storage: GET /packagecontrol/package/latest/storageinfo?groupType= (the Portal preselects the first);
- version: GET /packagecontrol/stg/{stgId}/version?groupType= (default: the newest);
- install: POST /upgradecontrol/devgroup/upgrader {agentIds:[one], gid:[], groupType, version, pkgOwnerId:
           the app's ownerId, stgId, filter:false}; the Worker picks the package for the device's platform.
Solutions (kind SOLUTION) use another API (upgrader/soln) and stay in the Portal. A new install always
needs an explicit yes: auto-confirm never applies.

Uninstall, like the Portal's 'installed' tab: the device's installed software from
GET /packagecontrol/device/packages/install; only items with removable=true (the Portal disables the button
otherwise), never the DeviceOn agent; DELETE /upgradecontrol/upgrader {agentIds:[one], stgId: storageId,
pkgOwnerId, pkgName: installedPkgName}. Always needs an explicit yes.
"""

from __future__ import annotations

import re
from typing import Any

from mcp.server.fastmcp.exceptions import ToolError

from ...actions import issue_action
from ...client import DeviceOnError
from ...deps import Deps
from ..common.devices import agent_id, device_ref, get_device_checked, require_online
from .checks import check_ota_readiness
from .install import accepted_or_rejected, recheck
from .status import _AGENT_TYPE

ACTION = "app_install"
UNINSTALL_ACTION = "app_uninstall"
INSTALLABLE_KINDS = {"APP", "CONTAINER"}

WARNING = ("INSTALLS NEW SOFTWARE on the device (it was not installed before): the installer runs with system "
           "rights and may start services or restart the application. Removing it later is an uninstall from "
           "the Portal.")


def _version_key(v: Any) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", str(v or "")))


def _app_item(a: dict) -> dict:
    kind = a.get("kind")
    item = {"app": a.get("groupType"), "title": a.get("title"), "kind": kind, "company": a.get("comName"),
            "description": (a.get("descriptionShort") or "")[:200]}
    if kind not in INSTALLABLE_KINDS:
        item["install"] = "Portal only (solution package)"
    return {k: v for k, v in item.items() if v not in (None, "")}


async def _apps(deps: Deps, aid: str) -> list[dict]:
    try:
        return await deps.client.ota_installable_apps(aid)
    except DeviceOnError as ex:
        raise ToolError(f"cannot read the installable apps: {ex}") from ex


async def list_installable_apps(deps: Deps, did: int, filter: str | None = None, limit: int = 100) -> dict:
    limit = max(1, min(limit, 200))
    dev = await get_device_checked(deps, did)
    apps = [_app_item(a) for a in await _apps(deps, agent_id(dev)) if a.get("groupType")]
    if filter:
        f = filter.lower()
        apps = [a for a in apps if f in str(a.get("title", "")).lower() or f in str(a.get("app", "")).lower()]
    apps.sort(key=lambda a: str(a.get("title") or a.get("app")).lower())
    notes = ["Apps the device's platform supports and that are not installed yet (the Portal's 'installable "
             "apps' tab). Updates of installed software are in check_ota_readiness instead."]
    if ACTION in deps.actions:
        notes.append("Install one with request_app_install(did, app=<app>[, version]).")
    else:
        notes.append("Installing from here needs the ota_control toolset; otherwise use the Portal.")
    if len(apps) > limit:
        notes.append(f"{len(apps) - limit} more not shown; use filter.")
    return {"device": {**device_ref(dev), "online": bool(dev.get("connected"))}, "total": len(apps),
            "apps": apps[:limit], "notes": notes}


async def _resolve(deps: Deps, dev: dict, app: str, version: str | None) -> dict:
    aid = agent_id(dev)
    want = app.strip().lower()
    apps = await _apps(deps, aid)
    found = next((a for a in apps if str(a.get("groupType") or "").lower() == want), None) \
        or next((a for a in apps if str(a.get("title") or "").lower() == want), None)
    if found is None:
        try:
            installed = await deps.client.ota_device_packages(aid)
        except DeviceOnError:
            installed = []
        if any(want in (str(p.get("title") or "").lower(), str(p.get("pkgType") or "").lower().split("(")[0])
               for p in installed):
            raise ToolError(f"'{app}' is already installed on this device; for a newer version use "
                            "check_ota_readiness + request_ota_install.")
        names = sorted(str(a.get("groupType")) for a in apps if a.get("groupType"))
        raise ToolError(f"'{app}' is not an app this device can install. "
                        + (f"Installable: {', '.join(names[:40])}." if names else "No installable apps found."))
    if found.get("kind") not in INSTALLABLE_KINDS:
        raise ToolError(f"'{found.get('title')}' is a {found.get('kind')} package; install it from the Portal.")

    group_type = found["groupType"]
    try:
        storages = await deps.client.ota_app_latest_storages(group_type)
    except DeviceOnError as ex:
        raise ToolError(f"cannot find the storage of '{group_type}': {ex}") from ex
    if not storages or storages[0].get("stgId") is None:
        raise ToolError(f"no storage holds '{group_type}'; install it from the Portal.")
    stg = storages[0]
    try:
        versions = await deps.client.ota_app_versions(stg["stgId"], group_type)
    except DeviceOnError as ex:
        raise ToolError(f"cannot read the versions of '{group_type}': {ex}") from ex
    versions = sorted((v for v in versions if v.get("version")), key=lambda v: _version_key(v["version"]),
                      reverse=True)
    if not versions:
        raise ToolError(f"no version of '{group_type}' found in storage {stg.get('stgName')}.")
    if version:
        chosen = next((v for v in versions if v["version"] == version.strip()), None)
        if chosen is None:
            raise ToolError(f"version {version} of '{group_type}' not found. Available: "
                            + ", ".join(v["version"] for v in versions[:20]) + ".")
    else:
        chosen = versions[0]
    return {"group_type": group_type, "title": found.get("title") or group_type, "owner_id": found.get("ownerId", 0),
            "company": found.get("comName"), "stg_id": stg["stgId"], "stg_name": stg.get("stgName"),
            "version": chosen["version"], "platforms": chosen.get("platforms") or [],
            "signed": any(chosen.get("signatures") or []), "newest": chosen is versions[0]}


async def request_app_install(deps: Deps, did: int, app: str, version: str | None = None, reason: str = "") -> dict:
    if not (app or "").strip():
        raise ToolError("app is required: the 'app' value from list_installable_apps.")
    dev = await get_device_checked(deps, did)
    require_online(dev, "an app install")
    pkg = await _resolve(deps, dev, app, version)

    readiness = await check_ota_readiness(deps, did)
    if readiness["verdict"] == "blocked":
        problems = [f"{c['check']}: {c['detail']}" + (f" (fix: {c['fix']})" if c.get("fix") else "")
                    for c in readiness["checks"] if c["status"] == "block"]
        raise ToolError("app install refused, the readiness check is blocked: " + "; ".join(problems))

    warnings = [WARNING]
    warnings += [f"{c['check']}: {c['detail']}" + (f" (fix: {c['fix']})" if c.get("fix") else "")
                 for c in readiness["checks"] if c["status"] == "warn"]
    if not pkg["signed"]:
        warnings.append("this version has no package signature.")
    if not pkg["newest"]:
        warnings.append(f"{pkg['version']} is not the newest version.")

    summary: dict[str, Any] = {
        "device": {**device_ref(dev), "os": dev.get("ostype"), "agent_version": dev.get("version")},
        "install": f"NEW: {pkg['title']} {pkg['version']}",
        "app": pkg["group_type"],
        "company": pkg["company"],
        "platforms": pkg["platforms"] or None,
        "storage": pkg["stg_name"],
        "readiness": readiness["verdict"],
        "reason": reason or None,
    }
    params = {"did": did, "agent_id": agent_id(dev), "group_type": pkg["group_type"], "version": pkg["version"],
              "stg_id": pkg["stg_id"], "pkg_owner_id": pkg["owner_id"], "title": pkg["title"]}
    return await issue_action(deps, ACTION, params, summary, warnings, auto_ok=False)


async def execute(deps: Deps, params: dict) -> dict:
    dev = await recheck(deps, params)
    try:
        rows = await deps.client.ota_install_app(params["agent_id"], params["group_type"], params["version"],
                                                 params["stg_id"], params["pkg_owner_id"])
    except DeviceOnError as ex:
        raise ToolError(f"the server refused the install request: {ex}") from ex
    nxt = (f"The server accepted the job; the agent now downloads and installs {params['title']}. Now call "
           f"wait_for_ota_completion(did={params['did']}, pkg_name='{params['group_type']}') to follow it to the "
           "end and report the result; do not ask the user to check back.")
    return accepted_or_rejected(dev, rows, params["agent_id"], f"{params['group_type']} {params['version']}", nxt)


# ---- installed apps and uninstall --------------------------------------------------------------

def _is_agent(p: dict) -> bool:
    return bool(_AGENT_TYPE.match(p.get("pkgType") or "") or _AGENT_TYPE.match(p.get("installedPkgName") or ""))


def _installed_item(p: dict) -> dict:
    agent = _is_agent(p)
    item = {"title": p.get("title") or p.get("pkgType"), "type": p.get("pkgType"),
            "installed_version": p.get("pkgVersion"), "latest_version": p.get("versionMaxNum"),
            "update_available": p.get("versionIsMax") is False, "installed_package": p.get("installedPkgName"),
            "removable": bool(p.get("removable")) and not agent}
    if agent:
        item["is_agent"] = True
    return {k: v for k, v in item.items() if v not in (None, "")}


async def _installed(deps: Deps, aid: str) -> list[dict]:
    try:
        return await deps.client.ota_device_packages(aid)
    except DeviceOnError as ex:
        raise ToolError(f"cannot read the installed software: {ex}") from ex


async def list_installed_apps(deps: Deps, did: int, filter: str | None = None) -> dict:
    dev = await get_device_checked(deps, did)
    items = [_installed_item(p) for p in await _installed(deps, agent_id(dev))]
    if filter:
        f = filter.lower()
        items = [i for i in items if f in str(i.get("title", "")).lower() or f in str(i.get("type", "")).lower()]
    items.sort(key=lambda i: str(i.get("title")).lower())
    notes = ["Software DeviceOn installed or tracks on this device (the Portal's 'installed' tab), not every "
             "program in Windows/Linux."]
    if UNINSTALL_ACTION in deps.actions:
        notes.append("Uninstall a removable one with request_app_uninstall(did, app=<title or type>); update one "
                     "with check_ota_readiness + request_ota_install.")
    return {"device": {**device_ref(dev), "online": bool(dev.get("connected"))}, "total": len(items),
            "apps": items, "notes": notes}


def _keys(p: dict) -> set[str]:
    t = str(p.get("pkgType") or "").lower()
    return {str(p.get("title") or "").lower(), t, t.split("(")[0], str(p.get("installedPkgName") or "").lower()} - {""}


async def request_app_uninstall(deps: Deps, did: int, app: str, reason: str = "") -> dict:
    want = (app or "").strip().lower()
    if not want:
        raise ToolError("app is required: a title or type from list_installed_apps.")
    dev = await get_device_checked(deps, did)
    require_online(dev, "an uninstall")
    aid = agent_id(dev)
    items = await _installed(deps, aid)
    found = next((p for p in items if want in _keys(p)), None)
    if found is None:
        names = sorted({str(p.get("title") or p.get("pkgType")) for p in items})
        raise ToolError(f"'{app}' is not installed through DeviceOn on this device. "
                        + (f"Installed: {', '.join(names)}." if names else "Nothing is installed through DeviceOn."))
    title = found.get("title") or found.get("pkgType")
    if _is_agent(found):
        raise ToolError("the DeviceOn agent cannot be uninstalled remotely: the device would lose its connection.")
    if not found.get("removable"):
        raise ToolError(f"'{title}' is not removable: its package defines no uninstall step (the Portal disables "
                        "the uninstall button too).")
    if not found.get("installedPkgName") or found.get("storageId") is None:
        raise ToolError(f"the server did not report the installed package of '{title}'; uninstall it from the Portal.")
    params = {"did": did, "agent_id": aid, "pkg_name": found["installedPkgName"], "stg_id": found["storageId"],
              "pkg_owner_id": found.get("pkgOwnerId", 0), "title": title}
    await recheck(deps, params)      # locked / job running: refuse now rather than at confirm

    summary: dict[str, Any] = {
        "device": {**device_ref(dev), "os": dev.get("ostype")},
        "uninstall": f"{title} {found.get('pkgVersion') or ''}".strip(),
        "package": found["installedPkgName"],
        "reason": reason or None,
    }
    warnings = [f"REMOVES {title} from the device by running its package's uninstall step; the application stops "
                "and its files are removed. Reinstalling it later is a new install."]
    return await issue_action(deps, UNINSTALL_ACTION, params, summary, warnings, auto_ok=False)


async def execute_uninstall(deps: Deps, params: dict) -> dict:
    dev = await recheck(deps, params)
    try:
        rows = await deps.client.ota_uninstall(params["agent_id"], params["pkg_name"], params["stg_id"],
                                               params["pkg_owner_id"])
    except DeviceOnError as ex:
        raise ToolError(f"the server refused the uninstall request: {ex}") from ex
    nxt = (f"The server accepted the job; the agent now uninstalls {params['title']}. Now call "
           f"wait_for_ota_completion(did={params['did']}, pkg_name='{params['pkg_name']}') to follow it to the end "
           "and report the result; do not ask the user to check back.")
    return accepted_or_rejected(dev, rows, params["agent_id"], params["pkg_name"], nxt)
