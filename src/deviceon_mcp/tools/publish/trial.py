"""Trial install of an App Store app on ONE test device: install, check, uninstall, check, i.e. the device ends
as it was before. Meant right after request_publish_app / request_publish_version, before the app goes to more
devices.

- list_trial_devices: online devices the server would install this version on (otadevicemanager caninstall),
  minus devices that already have the app (the trial ends with an uninstall, which would remove their copy).
- request_trial_install(app, did): refuses an app version without an uninstall step (it could not clean up) or a
  device whose OTA readiness is 'blocked'; returns the plan for the user to approve.
- confirm_action runs it:
  1. install like request_app_install (POST upgradecontrol/devgroup/upgrader) and wait for the result; the
     package's install.bat already fails (exit 2) when nothing appears in Programs and Features,
  2. check DeviceOn lists it as installed with this version,
  3. uninstall like request_app_uninstall (DELETE upgradecontrol/upgrader) and wait; uninstall.bat fails unless
     the entry is gone from Programs and Features,
  4. check DeviceOn no longer lists it.
  A failed install that still left the app behind is uninstalled too, so the test device is cleaned up whenever
  possible. Waits are bounded by DEVICEON_TRIAL_TIMEOUT_SEC (default 600 s, inside the usual 11-minute MCP tool
  timeout); on a timeout the result says what is still running and how to clean up.
"""

from __future__ import annotations

from typing import Any

from mcp.server.fastmcp.exceptions import ToolError

from ...actions import issue_action
from ...client import DeviceOnError
from ...deps import Deps
from ..common.devices import agent_id, device_ref, get_device_checked, require_online
from ..ota import checks, status
from ..ota.install import recheck
from .publish import _app_versions, _call

ACTION = "trial_install"
PENDING = ("result_pending", "no_result_recorded")   # job ended, result event not written yet
MAX_DEVICES = 20

CLEAN_NOTE = ("The trial installs the app, checks it is really installed (Programs and Features and the DeviceOn "
              "installed list), then uninstalls it and checks it is gone, so the test device ends as it was before.")


def _app_on_device(packages: list[dict], group_type: str) -> dict | None:
    """The device's installed-software entry of an app (pkgType '<groupType>(<tag>)'), any version."""
    want = group_type.lower()
    for p in packages:
        types = {str(p.get("pkgType") or "").lower().split("(")[0], str(p.get("pkgGroup") or "").lower(),
                 str(p.get("installedPkgName") or "").lower().split("(")[0]}
        if want in types:
            return p
    return None


async def _installed(deps: Deps, aid: str) -> list[dict]:
    try:
        return await deps.client.ota_device_packages(aid)
    except DeviceOnError as ex:
        raise ToolError(f"cannot read the device's installed software: {ex}") from ex


async def _resolve_version(deps: Deps, app: str, version: str | None) -> tuple[str, dict, dict]:
    group_type = app.strip()
    stg, versions = await _app_versions(deps, group_type)
    if stg is None:
        raise ToolError(f"app '{group_type}' has no package in the App Store (pass the app id, e.g. 'PuTTY').")
    if version:
        v = next((x for x in versions if x["version"] == version.strip()), None)
        if v is None:
            raise ToolError(f"'{group_type}' has no version {version}. Versions: "
                            + ", ".join(x["version"] for x in versions) + ".")
    else:
        v = versions[0]
    return group_type, stg, v


async def list_trial_devices(deps: Deps, app: str, version: str | None = None, group: str | None = None) -> dict:
    group_type, _stg, v = await _resolve_version(deps, app, version)
    found = await status.list_installable_devices(deps, group_type=group_type, version=v["version"], group=group)
    devices, skipped = [], []
    for d in found["devices"][:MAX_DEVICES]:
        did = d.get("did")
        try:
            dev = await get_device_checked(deps, int(did))
        except (ToolError, TypeError, ValueError):
            continue
        item = {"did": did, "name": dev.get("name") or d.get("name"), "os": dev.get("ostype"),
                "agent_version": dev.get("version"), "groups": d.get("groups")}
        has = _app_on_device(await _installed(deps, agent_id(dev)), group_type)
        if has:
            skipped.append({**item, "why": f"already has {group_type} {has.get('pkgVersion') or ''}".strip()
                            + "; the trial's uninstall would remove it"})
        else:
            devices.append({k: val for k, val in item.items() if val not in (None, "", [])})
    out: dict[str, Any] = {
        "app": group_type, "version": v["version"], "platforms": v.get("platforms") or [],
        "devices": devices,
        "notes": ["Ask the user which device to use as the test machine; say that the trial cleans up after "
                  "itself: " + CLEAN_NOTE + " Then call request_trial_install(app, did)."],
    }
    if skipped:
        out["not_suitable"] = skipped
    if not devices:
        out["notes"].insert(0, "No suitable online device: the app's operating system must match the device's "
                               "agent tag, and the device must not have the app already.")
    if len(found["devices"]) > MAX_DEVICES:
        out["notes"].append(f"only the first {MAX_DEVICES} devices are listed; pass group to narrow it down.")
    return out


async def request_trial_install(deps: Deps, app: str, did: int, version: str | None = None) -> dict:
    group_type, stg, v = await _resolve_version(deps, app, version)
    dev = await get_device_checked(deps, did)
    require_online(dev, "a trial install")
    aid = agent_id(dev)
    has = _app_on_device(await _installed(deps, aid), group_type)
    if has:
        raise ToolError(f"{dev.get('name')} already has {group_type} {has.get('pkgVersion') or ''}; the trial ends "
                        "with an uninstall, which would remove it. Pick a device without the app "
                        "(list_trial_devices).")
    offered = await status.list_installable_devices(deps, group_type=group_type, version=v["version"])
    if not any(str(d.get("did")) == str(did) for d in offered["devices"]):
        raise ToolError(f"the server does not offer {group_type} {v['version']} to {dev.get('name')} (operating "
                        "system / agent tag does not match, or an install of it is running). See list_trial_devices.")
    detail = {}
    try:
        detail = await deps.client.publish_app_detail(group_type)
    except DeviceOnError:
        pass
    pkgs = await _call("the app's packages", deps.client.publish_packages_by_type(stg["stgId"], group_type))
    mine = [p for p in pkgs if str(p.get("pkgVersion") or p.get("version")) == v["version"]]
    if mine and all("pkgFeatureTags" in p for p in mine) \
            and not any("remove" in str(p.get("pkgFeatureTags") or "").lower() for p in mine):
        raise ToolError(f"{group_type} {v['version']} has no uninstall step, so the trial could not clean up the "
                        "test device. Install it with request_app_install if you want to keep it there.")

    readiness = await checks.check_ota_readiness(deps, did)
    if readiness["verdict"] == "blocked":
        problems = [f"{c['check']}: {c['detail']}" for c in readiness["checks"] if c["status"] == "block"]
        raise ToolError("trial refused, the device's OTA readiness is blocked: " + "; ".join(problems))
    warnings = ["INSTALLS the app on the test device with system rights (it may start services), then REMOVES it "
                "again; the device is busy with OTA jobs meanwhile."]
    warnings += [f"{c['check']}: {c['detail']}" for c in readiness["checks"] if c["status"] == "warn"]

    title = detail.get("title") or group_type
    summary = {
        "test_device": {**device_ref(dev), "os": dev.get("ostype")},
        "app": f"{title} {v['version']}",
        "plan": ["1. install it (download + install script, which checks Programs and Features)",
                 "2. check DeviceOn lists it as installed",
                 "3. uninstall it (uninstall script, waits until it is gone from Programs and Features)",
                 "4. check DeviceOn no longer lists it"],
        "clean_up": CLEAN_NOTE,
        "time_limit_sec": deps.settings.trial_timeout_sec,
        "readiness": readiness["verdict"],
    }
    params = {"did": did, "agent_id": aid, "group_type": group_type, "version": v["version"], "stg_id": stg["stgId"],
              "pkg_owner_id": detail.get("ownerId", 0), "title": title}
    return await issue_action(deps, ACTION, params, summary, warnings, auto_ok=False)


def _job_brief(res: dict) -> dict:
    job = res.get("job") or {}
    out = {"result": res.get("result"), "waited_sec": res.get("waited_sec"), "session_id": job.get("session_id")}
    for k in ("error", "installer_output", "agent_error_number"):
        if job.get(k):
            out[k] = job[k]
    return {k: v for k, v in out.items() if v not in (None, "", [])}


async def execute(deps: Deps, params: dict) -> dict:
    dev = await recheck(deps, params)
    did, aid, gt, ver = params["did"], params["agent_id"], params["group_type"], params["version"]
    budget = deps.settings.trial_timeout_sec
    start = deps.now_ms()

    def left() -> int:
        return int(budget - (deps.now_ms() - start) / 1000)

    report: dict[str, Any] = {"test_device": device_ref(dev), "app": f"{params['title']} {ver}"}

    # 1. install
    try:
        rows = await deps.client.ota_install_app(aid, gt, ver, params["stg_id"], params["pkg_owner_id"])
    except DeviceOnError as ex:
        raise ToolError(f"the server refused the install request: {ex}") from ex
    row = next((r for r in rows if r.get("agentId") == aid), rows[0] if rows else {})
    if row.get("errorCode") != "SUCCESS":
        return {**report, "result": "install_not_started", "device_clean": True,
                "error": row.get("errorCode"), "server_message": row.get("oprtRetMsg"),
                "next_step": "Nothing was installed. Fix the cause, then run the trial again."}
    inst = await status.wait_for_ota_completion(deps, did, pkg_name=gt, timeout_sec=max(60, int(budget * 0.6)),
                                                since_ms=start)
    report["install"] = _job_brief(inst)
    if inst.get("result") == "timeout" or not inst.get("finished"):
        return {**report, "result": "install_timeout", "device_clean": None,
                "next_step": (f"The install is still running. Call wait_for_ota_completion(did={did}, pkg_name='{gt}'), "
                              f"then remove it with list_installed_apps(did={did}) + request_app_uninstall.")}

    # 2. installed?
    entry = _app_on_device(await _installed(deps, aid), gt)
    installed_ok = (inst.get("result") == "success" or inst.get("result") in PENDING)         and entry is not None and str(entry.get("pkgVersion")) == ver
    if inst.get("result") in PENDING and installed_ok:
        report["install"]["note"] = "result not recorded yet; judged by the DeviceOn installed list"
    report["installed_check"] = (f"DeviceOn lists {gt} {entry.get('pkgVersion')}" if entry
                                 else "DeviceOn does not list the app")
    if entry is None:
        # nothing to clean up (a failed install.bat removes nothing, but DeviceOn has no entry to uninstall)
        return {**report, "result": "install_failed", "device_clean": None,
                "next_step": (f"Call diagnose_ota_failure(did={did}, pkg_name='{gt}') for the cause. If the installer "
                              "left files behind, DeviceOn cannot remove them (it has no installed entry); "
                              "check the device.")}

    # 3. uninstall (also after a failed install that still left the app behind)
    if not entry.get("removable") or not entry.get("installedPkgName") or entry.get("storageId") is None:
        return {**report, "result": "cannot_uninstall", "device_clean": False,
                "next_step": "DeviceOn reports the app as not removable; remove it on the device by hand."}
    pkg_name = str(entry["installedPkgName"])
    uninstall_start = deps.now_ms()
    try:
        rows = await deps.client.ota_uninstall(aid, pkg_name, entry["storageId"], entry.get("pkgOwnerId", 0))
    except DeviceOnError as ex:
        rows = [{"agentId": aid, "errorCode": "FAILED", "oprtRetMsg": str(ex)}]
    row = next((r for r in rows if r.get("agentId") == aid), rows[0] if rows else {})
    if row.get("errorCode") != "SUCCESS":
        return {**report, "result": "uninstall_not_started", "device_clean": False,
                "error": row.get("errorCode"), "server_message": row.get("oprtRetMsg"),
                "next_step": f"The app is still installed. Remove it with request_app_uninstall(did={did}, app='{gt}')."}
    un = await status.wait_for_ota_completion(deps, did, pkg_name=pkg_name, timeout_sec=max(60, left()),
                                              since_ms=uninstall_start)
    report["uninstall"] = _job_brief(un)
    if un.get("result") == "timeout" or not un.get("finished"):
        return {**report, "result": "uninstall_timeout", "device_clean": None,
                "next_step": f"The uninstall is still running. Call wait_for_ota_completion(did={did}, "
                             f"pkg_name='{pkg_name}') and check list_installed_apps(did={did})."}

    # 4. gone?
    still = _app_on_device(await _installed(deps, aid), gt)
    if un.get("result") in PENDING and still is None:
        # Not judged by the installed list: DeviceOn drops the app from it even when the uninstall fails.
        return {**report, "result": "uninstall_result_pending", "device_clean": None,
                "next_step": (f"The uninstall ended but its result is not recorded yet (written asynchronously). Call "
                              f"get_ota_status(did={did}) in a minute: the uninstall job must show success.")}
    uninstall_ok = un.get("result") == "success" and still is None
    report["removed_check"] = "DeviceOn no longer lists the app" if still is None else "DeviceOn still lists the app"
    if not uninstall_ok:
        return {**report, "result": "uninstall_failed", "device_clean": False,
                "next_step": (f"Call diagnose_ota_failure(did={did}) for the cause. Note: DeviceOn may drop the app "
                              "from its installed list even when the uninstall failed, so check the device "
                              "(Programs and Features).")}
    if not installed_ok:
        return {**report, "result": "install_failed", "device_clean": True,
                "next_step": f"The install failed (the leftovers were removed). Call diagnose_ota_failure(did={did}) "
                             "for the cause, fix the package and publish again."}
    return {**report, "result": "passed", "device_clean": True,
            "next_step": "Install and uninstall both worked and the test device is clean. The app is ready for more "
                         "devices (request_app_install / OTA in the Portal)."}
