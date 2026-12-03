"""Tests of the 'ota' (read-only) and 'ota_control' toolsets against the fake backend.

Response shapes follow the backend source (com.rest.ota, OTALib InformationsFromDB,
DeviceUpgradeEventHandler, DeviceGroupMgmt.getDeviceUpgradeImageData), read 2026-12.
"""

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from deviceon_mcp import actions
from deviceon_mcp.tools import register_toolsets
from deviceon_mcp.tools.ota import apps, checks, codes, images, install, status

from fake_deviceon import AGENT_ID, DID

MIN = 60_000
DAY = 24 * 60 * MIN
PKG = "WISEAgent-1.5.3-x86-Windows.zip"
IMG = "OSImage-2.1.0-AIMB.zip"


def _quiet(fake):
    """Move the fake clock out of the CPU spike (it starts at a peak)."""
    fake.now += 90_000


def _image(fake):
    fake.ota_image = {"platform": "AIMB", "current_version": "2.0.0", "upgrade": True, "packages": [
        {"stgId": 1, "pkgOwnerId": 1, "pkgName": IMG, "pkgVersion": "2.1.0", "target_version": "2.1.0",
         "isVerified": True, "checkedAt": "2026-11-30 08:00:00.0"}]}


def _job(fake, ts, error, msg="", act="UPGRADE", pkg=PKG, session=11, duration=-1):
    fake.ota_jobs.append({"sessionId": session, "otaTs": ts, "otaAct": act, "devId": AGENT_ID, "pkgName": pkg,
                          "pkgGroup": pkg.split("-")[0], "pkgVer": "1.5.3", "errorCode": error,
                          "errorMsg": msg, "otaDuration": duration})


DEPLOY_FAIL_MSG = (f"{PKG} #TK#deploy finished#TK##TK#. Result:#TK# (2513)#TK#Deploy file exec failed#TK##TK#.#TK#"
                   "\nsetup.exe exit code 1603: another installation is in progress")


# ---- codes --------------------------------------------------------------------------------

def test_code_table_is_generated_from_the_java_enum():
    assert codes.lookup("CURLE_COULDNT_CONNECT") == {"name": "CURLE_COULDNT_CONNECT", "code": 200007,
                                                     "message": "Failed to connect to host or proxy"}
    assert codes.lookup(number=3100)["name"] == "OTA_IMAGE_INVALID_STORAGE_NO_SPACE"
    assert codes.lookup("NOPE") is None


def test_parse_ota_event_message():
    p = codes.parse_ota_event_message(DEPLOY_FAIL_MSG)
    assert p["package"] == PKG and p["stage"] == "deploy" and p["agent_error_number"] == 2513
    assert p["error"]["name"] == "SUEC_CORE_S_DP_EXEC_FAILED"
    assert p["installer_output"].startswith("setup.exe exit code 1603")
    ok = codes.parse_ota_event_message(f"(Line-B-AOI-03){PKG} #TK#download finished#TK##TK#. Result:#TK# #TK#Success#TK##TK#.#TK#")
    assert ok["stage"] == "download" and ok["error"]["name"] == "SUCCESS" and "agent_error_number" not in ok
    assert codes.parse_ota_event_message("Device disconnected") is None


def test_history_item_picks_the_specific_event_from_a_multi_event_error_msg():
    # setOTADeviceInfoFromEvent joins events with CRLF; installer output inside one event follows a bare LF
    dl_ok = f"{PKG} #TK#download finished#TK##TK#. Result:#TK# #TK#Success#TK##TK#.#TK#"
    item = status.history_item({"sessionId": 5, "otaTs": 1_800_000_000_000, "otaAct": "UPGRADE", "pkgName": PKG,
                                "errorCode": "DEPLOY_FAILED", "errorMsg": DEPLOY_FAIL_MSG + "\r\n" + dl_ok})
    assert item["error"]["name"] == "SUEC_CORE_S_DP_EXEC_FAILED" and "1603" in item["installer_output"]


def test_categories_and_remediation():
    assert codes.category_of("CURLE_COULDNT_RESOLVE_HOST") == "network"
    assert codes.category_of("OTA_IMAGE_INVALID_STORAGE_NO_SPACE") == "disk_space"
    assert codes.category_of("OTA_IMAGE_INVALID_HW_NOT_MATCH") == "compatibility"
    assert codes.category_of("SUEC_CORE_I_INTERNAL_ERROR") == "agent"
    assert codes.category_of("SUEC_CORE_S_DP_EXEC_FAILED") == "install"
    assert codes.explain("DEVICE_PROTECTED")["category"] == "precondition"
    assert codes.explain("SUCCESS") == {"category": "success"}
    assert codes.explain(None)["remediation"]


def test_fix_status_error_undoes_the_ordinal_bug():
    # CONNECTION_FAILED (48) is stored as 48 and read back as values()[48] = OUTOF_DISK_LIMITATION
    assert status.fix_status_error("OUTOF_DISK_LIMITATION")["name"] == "CONNECTION_FAILED"
    assert status.fix_status_error("DOWNLOAD_FAILED")["name"] == "DOWNLOAD_FAILED"   # < 40: unaffected
    assert status.fix_status_error(None) is None


# ---- candidates / installable -------------------------------------------------------------

async def test_list_ota_candidates(deps, fake):
    r = await status.list_ota_candidates(deps)
    assert r["candidates"] == 0 and r["scanned_devices"] == 2
    _image(fake)
    fake.ota_agent_update = True
    fake.lock = "OTA: Device is upgrading package..."
    r = await status.list_ota_candidates(deps)
    (d,) = r["devices"]
    assert d["did"] == DID and d["agent_update_available"] and d["locked_by"].startswith("OTA:")
    assert d["image"]["package_base_version"] == "2.0.0"
    assert d["image"]["installable_packages"] == [{"pkg_name": IMG, "target_version": "2.1.0", "verified_package": True,
                                                   "validated_at": "2026-11-30 08:00:00.0"}]
    fake.ota_agent_update = False
    assert (await status.list_ota_candidates(deps, kind="agent"))["candidates"] == 0
    assert (await status.list_ota_candidates(deps, kind="image"))["candidates"] == 1
    with pytest.raises(ToolError):
        await status.list_ota_candidates(deps, kind="bios")


async def test_list_ota_candidates_uses_the_portal_live_package_count(deps, fake):
    """Real-device case (2026-12-02): the Portal badge showed 1 app update while upgradeapp was false."""
    fake.ota_new_pkg_cnt = {AGENT_ID: 1}
    fake.ota_device_packages_status = 403   # only the count is readable: the estimate applies
    r = await status.list_ota_candidates(deps, kind="app")
    (d,) = r["devices"]
    assert d["did"] == DID and d["app_update_available"] and d["updatable_packages"] == 1
    assert any("updatable_packages" in n for n in r["notes"])
    # With an agent update, a count of 1 may be just the agent: no app update is claimed.
    fake.ota_agent_update = True
    (d,) = (await status.list_ota_candidates(deps))["devices"]
    assert d["agent_update_available"] and not d["app_update_available"]
    fake.ota_new_pkg_cnt = {AGENT_ID: 2}
    (d,) = (await status.list_ota_candidates(deps))["devices"]
    assert d["app_update_available"] and d["updatable_packages"] == 2
    # Without permission for that API, fall back to the flags and say so.
    fake.ota_agent_update = False
    fake.ota_group_devices_status = 403
    r = await status.list_ota_candidates(deps, kind="app")
    assert r["candidates"] == 0 and any("may be missed" in n for n in r["notes"])


BBB_OLD = {"pkgName": "bbb(win,x64,x86)-v7.8.7-0123456789abcdef0123456789abcdef.zip", "pkgType": "bbb(win,x64,x86)",
           "pkgVersion": "7.8.6", "versionMaxNum": "7.8.7", "versionIsMax": False, "title": "bbb",
           "installedPkgName": "bbb(win,x64,x86)-v7.8.6-ddf29cd012db1d2e7956659d5c500030.zip", "icon": "data:...",
           "storageId": 3, "pkgOwnerId": 2}
AGENT_CUR = {"pkgName": "DeviceOnAgent(win,x64)-v2.0.37.0-aa.zip", "pkgType": "DeviceOnAgent(win,x64)",
             "pkgVersion": "2.0.37.0", "versionMaxNum": "2.0.37.0", "versionIsMax": True, "title": "DeviceOn Agent"}


async def test_candidates_and_readiness_agree_and_name_the_package(deps, fake):
    """Real-device case (2026-12-02): readiness said app_update_available false while the candidates
    list said true, and neither gave the package name to check."""
    fake.ota_device_packages = {AGENT_ID: [BBB_OLD, AGENT_CUR]}
    fake.ota_known_types.add("bbb(win,x64,x86)")
    (d,) = (await status.list_ota_candidates(deps, kind="app"))["devices"]
    assert d["app_update_available"] and d["updatable_packages"] == 1
    (u,) = d["updates"]
    assert u == {"title": "bbb", "pkg_type": "bbb(win,x64,x86)", "installed_version": "7.8.6",
                 "latest_version": "7.8.7", "pkg_name": BBB_OLD["pkgName"], "is_agent": False}

    r = await checks.check_ota_readiness(deps, DID)
    assert r["available_updates"]["app_update_available"] is True
    assert r["available_updates"]["updates"] == d["updates"] and "next" in r
    r = await checks.check_ota_readiness(deps, DID, pkg_name=BBB_OLD["pkgName"])
    assert r["package"]["upgrade"] == "bbb 7.8.6 -> 7.8.7"

    # An outdated agent counts as an agent update, not an app update.
    fake.ota_device_packages = {AGENT_ID: [{**AGENT_CUR, "pkgVersion": "2.0.25.0", "versionIsMax": False}]}
    (d,) = (await status.list_ota_candidates(deps))["devices"]
    assert d["agent_update_available"] and not d["app_update_available"]
    assert (await status.list_ota_candidates(deps, kind="app"))["candidates"] == 0
    # Everything current: no candidate, and readiness agrees.
    fake.ota_device_packages = {AGENT_ID: [AGENT_CUR]}
    assert (await status.list_ota_candidates(deps))["candidates"] == 0
    assert (await checks.check_ota_readiness(deps, DID))["available_updates"]["app_update_available"] is False


async def test_list_installable_devices(deps, fake):
    r = await status.list_installable_devices(deps, pkg_name=PKG)
    assert r["groups_checked"] == [{"gid": 1, "name": "Line-B"}]
    assert r["devices"] == [{"did": DID, "name": "Line-B-AOI-03", "groups": ["Line-B"]}]
    path, q, _ = fake.ota_requests[-1]
    assert path == "/rmm/otadevicemanager/group/1/devices/caninstall" and q == {"pkgName": PKG}
    r = await status.list_installable_devices(deps, group_type="WISEAgent", version="1.5.3", group="1")
    assert r["installable"] == 1 and fake.ota_requests[-1][1] == {"groupType": "WISEAgent", "version": "1.5.3"}
    with pytest.raises(ToolError, match="rejected"):
        await status.list_installable_devices(deps, pkg_name="Unknown-1.0.zip")
    with pytest.raises(ToolError, match="either"):
        await status.list_installable_devices(deps)
    with pytest.raises(ToolError, match="no device group"):
        await status.list_installable_devices(deps, pkg_name=PKG, group="Line-Z")


# ---- status / history ---------------------------------------------------------------------

async def test_get_ota_status(deps, fake):
    t = fake.now
    fake.ota_install_status = [
        {"devID": AGENT_ID, "pkgName": IMG, "pkgType": "OSImage", "statusCode": "DOWNLOADING", "errorCode": "SUCCESS",
         "percent": 42, "action": "NORMAL", "retryCnt": 0, "ts": t - MIN},
        {"devID": AGENT_ID, "pkgName": PKG, "statusCode": "DEPLOY_END", "errorCode": "SUCCESS", "ts": t - DAY}]
    fake.ota_schedules = [{"devID": AGENT_ID, "pkgType": "OSImage", "actType": "UPGRADE", "scheduleType": "ONCE",
                           "startYear": 2027, "startMonth": 1, "startDay": 2, "startHour": 3, "gid": 1, "groupName": "Line-B"}]
    _job(fake, t - 2 * 60 * MIN, "DEPLOY_FAILED", DEPLOY_FAIL_MSG, session=12)
    _job(fake, t - 3 * DAY, "SUCCESS", f"{PKG} #TK#deploy finished#TK##TK#. Result:#TK# #TK#Success#TK##TK#.#TK#",
         session=10, duration=95_000)
    r = await status.get_ota_status(deps, DID)
    assert r["in_progress"] == [{"package": IMG, "status": "DOWNLOADING", "percent": 42, "since": r["in_progress"][0]["since"],
                                 "retry_count": 0, "action": "NORMAL"}]
    assert r["schedules"] == [{"package_type": "OSImage", "action": "UPGRADE", "type": "ONCE",
                               "start": "2027-01-02 03:00:00", "group": "Line-B"}]
    assert r["history_source"] == "ota_jobs" and len(r["history"]) == 2
    fail = r["last_failure"]
    assert fail["session_id"] == 12 and fail["result"] == "failed"
    assert fail["error"]["name"] == "SUEC_CORE_S_DP_EXEC_FAILED" and fail["agent_error_number"] == 2513
    assert "1603" in fail["installer_output"]
    assert r["history"][1]["result"] == "success" and r["history"][1]["duration_sec"] == 95
    # status endpoints are asked for a single query (no server-side polling)
    assert all(h == "0" for p, _, h in fake.ota_requests if p.endswith("install/status"))


async def test_get_ota_status_falls_back_to_events_and_flags_stale_lock(deps, fake):
    fake.ota_summary_status = 400
    fake.lock = "OTA: Device is upgrading package..."
    fake.add_ota_event(fake.now - 10 * MIN, "error", "UPGRADE_DOWNLOAD", PKG, "download",
                       "Failed to connect to host or proxy", errno=7)
    r = await status.get_ota_status(deps, DID)
    assert r["history_source"] == "ota_events"
    assert r["last_failure"]["error"]["name"] == "CURLE_COULDNT_CONNECT"
    assert r["in_progress"] == [] and any("OTA lock" in n for n in r["notes"])


async def test_get_ota_batch_result(deps, fake):
    base = {"sessionId": 12, "otaTs": fake.now, "otaAct": "UPGRADE", "pkgName": PKG, "pkgGroup": "WISEAgent",
            "pkgVer": "1.5.3", "agentVer": "1.5.2", "otaDuration": -1}
    fake.ota_batches[12] = [
        {**base, "devId": "A1", "devName": "AOI-01", "errorCode": "DOWNLOAD_FAILED",
         "errorMsg": f"{PKG} #TK#download finished#TK##TK#. Result:#TK# (6)#TK#Couldn't resolve host name#TK##TK#.#TK#"},
        {**base, "devId": "A2", "devName": "AOI-02", "errorCode": "DEVICE_PROTECTED", "errorMsg": "#TK#Device is protected#TK#"},
        {**base, "devId": "A3", "devName": "AOI-03", "errorCode": "SUCCESS", "errorMsg": "", "otaDuration": 60_000}]
    r = await status.get_ota_batch_result(deps, 12)
    assert r["total"] == 2
    assert r["failures_by_reason"] == {"CURLE_COULDNT_RESOLVE_HOST": 1, "DEVICE_PROTECTED": 1}
    assert r["devices"][1]["result"] == "not_started"
    ok = await status.get_ota_batch_result(deps, 12, failed_only=False)
    assert [d["name"] for d in ok["devices"]] == ["AOI-03"] and ok["devices"][0]["duration_sec"] == 60


# ---- readiness ----------------------------------------------------------------------------

def _by_check(r):
    return {c["check"]: c for c in r["checks"]}


async def test_readiness_ready(deps, fake):
    _quiet(fake)
    fake.disks = {"Disk C:": (60390, 30000)}
    r = await checks.check_ota_readiness(deps, DID, PKG)
    c = _by_check(r)
    assert r["verdict"] == "ready", r
    assert c["package_match"]["status"] == "ok" and c["disk_space"]["status"] == "ok"
    assert c["protection"]["detail"] == "protection is off"


async def test_readiness_blocks_what_the_server_would_refuse(deps, fake):
    _quiet(fake)
    fake.protection["enable"] = True
    fake.lock = "OTA: Device is upgrading package..."   # stale: nothing running
    fake.disks = {"Disk C:": (60390, 600)}
    fake.ota_installable = {1: []}
    r = await checks.check_ota_readiness(deps, DID, PKG)
    assert r["verdict"] == "blocked"
    assert set(r["blocking"]) == {"protection", "device_lock", "disk_space", "package_match"}
    c = _by_check(r)
    assert "request_protection_action" in c["protection"]["fix"]
    assert "stale" in c["device_lock"]["detail"] and "restart" in c["device_lock"]["fix"]


async def test_readiness_running_job_offline_and_warnings(deps, fake):
    fake.ota_install_status = [{"pkgName": IMG, "statusCode": "DEPLOYING", "errorCode": "SUCCESS", "percent": 70}]
    fake.disks = {"Disk C:": (60390, 4000)}
    fake.drive_health = 20
    _image(fake)
    for i in range(3):
        fake.add_event(fake.now - (i + 1) * 60 * MIN, "warning", "DEVICE", "DEVICE_DISCONNECTED", "Device disconnected")
    fake.add_ota_event(fake.now - DAY, "error", "UPGRADE_DEPLOY", IMG, "deploy", "Deploy file exec failed", errno=2513)
    r = await checks.check_ota_readiness(deps, DID)   # CPU spike at the fake start time
    c = _by_check(r)
    assert c["running_ota"]["status"] == "block" and "DEPLOYING" in c["running_ota"]["detail"]
    assert c["disk_space"]["status"] == "warn" and "image" in c["disk_space"]["detail"]
    assert c["drive_health"]["status"] == "block"      # image update on a worn drive
    assert c["cpu_memory_load"]["status"] == "warn"
    assert c["connection_stability"]["status"] == "warn"
    assert c["recent_failures"]["status"] == "warn" and "Deploy file exec failed" in c["recent_failures"]["detail"]
    assert r["available_updates"]["image"]["installable_packages"][0]["pkg_name"] == IMG

    fake.connected = False
    r = await checks.check_ota_readiness(deps, DID, PKG)
    assert "online" in r["blocking"] and "package_match" not in _by_check(r)


async def test_readiness_unknown_package_and_old_agent(deps, fake):
    _quiet(fake)
    fake.agent_version = "1.4.10"
    with pytest.raises(ToolError, match="does not know package"):
        await checks.check_ota_readiness(deps, DID, "Unknown-1.0.zip")
    r = await checks.check_ota_readiness(deps, DID)
    assert _by_check(r)["agent_version"]["status"] == "warn"


# ---- failure diagnosis --------------------------------------------------------------------

async def test_diagnose_installer_failure(deps, fake):
    _job(fake, fake.now - 2 * 60 * MIN, "DEPLOY_FAILED", DEPLOY_FAIL_MSG)
    r = await checks.diagnose_ota_failure(deps, DID)
    assert r["found"] and r["source"] == "ota_jobs"
    assert r["failure"]["error"]["code"] == 2513
    assert r["diagnosis"]["category"] == "install"
    assert any("fetch_device_log" in s for s in r["next_steps"])
    assert any(f"pkg_name='{PKG}'" in s for s in r["next_steps"])
    assert r["evidence"]["disks_now"][0]["volume"] == "C:"
    assert any("untrusted" in n for n in r["notes"]) and "resolved" not in r


async def test_diagnose_precondition_and_later_success(deps, fake):
    _job(fake, fake.now - 60 * MIN, "SUCCESS", "", session=13)
    _job(fake, fake.now - 2 * DAY, "DEVICE_PROTECTED", "#TK#Device is protected#TK#", session=12)
    r = await checks.diagnose_ota_failure(deps, DID)
    assert r["failure"]["result"] == "not_started" and r["diagnosis"]["category"] == "precondition"
    assert r["evidence"]["protection_now"] == "protection is off"
    assert "later attempt succeeded" in r["resolved"]


async def test_diagnose_from_events_when_summary_fails(deps, fake):
    fake.ota_summary_status = 400
    fake.add_ota_event(fake.now - 30 * MIN, "error", "UPGRADE_DOWNLOAD", IMG, "download",
                       "Insufficient free storage space on the target device")
    fake.add_event(fake.now - 40 * MIN, "warning", "DEVICE", "DEVICE_DISCONNECTED", "Device disconnected")
    r = await checks.diagnose_ota_failure(deps, DID, pkg_name="OSImage")
    assert r["source"] == "ota_events" and r["diagnosis"]["category"] == "disk_space"
    assert r["failure"]["error"]["name"] == "OTA_IMAGE_INVALID_STORAGE_NO_SPACE"


async def test_diagnose_falls_back_to_last_status(deps, fake):
    fake.ota_summary_status = 400
    fake.ota_last_failed = [{"pkgName": PKG, "statusCode": "DOWNLOAD_END", "errorCode": "OUTOF_DISK_LIMITATION",
                             "ts": fake.now - DAY}]
    r = await checks.diagnose_ota_failure(deps, DID)
    assert r["source"] == "last_status" and r["failure"]["error"]["name"] == "CONNECTION_FAILED"
    assert r["diagnosis"]["category"] == "network"
    q = [q for p, q, _ in fake.ota_requests if p.endswith("lastfailed/upgradestatus")][0]
    assert q["statusType"] == "LFS"


async def test_diagnose_explains_backend_500_and_nothing_found(deps, fake):
    fake.ota_last_failed = 500
    r = await checks.diagnose_ota_failure(deps, DID)
    assert r["found"] is False and any("backend bug" in n for n in r["notes"])


# ---- OS image packages (repository) ---------------------------------------------------------

def _img_pkg(i, platform="jetson", **kw):
    return {"storageId": 6, "storageName": "Default_FTP", "pkgOwnerId": 1,
            "pkgName": f"Img{i}({platform},nvidia)-v0.{i}.0-abc.zip", "pkgType": f"Img{i}({platform},nvidia)",
            "pkgTag": f"{platform},nvidia", "pkgVersion": f"0.{i}.0", "timeStamp": 1764000000000 + i,
            "pkgTitle": f"Image {i}", "pkgIcon": "data:image/png;base64,AAAA", "verified": True,
            "imgPlatform": platform, "imgBaseVer": "36.3", "imgBaseAlias": "6.0",
            "imgTargetVer": "36.4.3", "imgTargetAlias": "6.2", **kw}


async def test_list_os_image_packages(deps, fake):
    fake.ota_image_pkgs = [_img_pkg(1), _img_pkg(2, "rockchip", imgBaseAlias="", imgTargetAlias="",
                                                 verified=False)]
    r = await images.list_os_image_packages(deps)
    assert r["total"] == 2
    p = r["packages"][0]
    assert p["pkg_name"].startswith("Img1") and p["platform"] == "jetson" and p["storage"] == "Default_FTP"
    assert p["upgrade_path"] == "36.3 (6.0) -> 36.4.3 (6.2)" and "pkgIcon" not in p and "uploaded" in p
    assert r["packages"][1]["upgrade_path"] == "36.3 -> 36.4.3"
    assert any("verified=false" in n for n in r["notes"])
    r = await images.list_os_image_packages(deps, platform="rockchip")
    assert r["total"] == 1 and r["packages"][0]["platform"] == "rockchip"
    r = await images.list_os_image_packages(deps, filter="Img1")
    assert [p["version"] for p in r["packages"]] == ["0.1.0"]


async def test_list_os_image_packages_pages_and_limits(deps, fake):
    fake.ota_image_pkgs = [_img_pkg(i) for i in range(150)]
    r = await images.list_os_image_packages(deps, limit=120)
    assert r["total"] == 150 and len(r["packages"]) == 120 and any("30 more" in n for n in r["notes"])
    r = await images.list_os_image_packages(deps, platform="jetson", limit=10)
    assert r["total"] == 150 and len(r["packages"]) == 10


# ---- registration -------------------------------------------------------------------------

OTA_TOOLS = {"list_ota_candidates", "list_installable_devices", "get_ota_status", "get_ota_batch_result",
             "check_ota_readiness", "diagnose_ota_failure", "wait_for_ota_completion", "list_installable_apps",
             "list_installed_apps", "list_os_image_packages"}


async def test_ota_toolset_is_read_only(deps):
    mcp = FastMCP("t")
    register_toolsets(mcp, deps, ("ota",))
    tools = {t.name: t for t in await mcp.list_tools()}
    assert set(tools) == OTA_TOOLS | {"list_devices"}       # no confirm_action: nothing to confirm
    assert all(tools[n].annotations.readOnlyHint for n in OTA_TOOLS)
    out = await mcp.call_tool("check_ota_readiness", {"did": DID})
    assert out


# ---- ota_control: request_ota_install -> confirm_action -------------------------------------

async def _control(deps) -> FastMCP:
    mcp = FastMCP("t")
    register_toolsets(mcp, deps, ("ota_control",))
    return mcp


async def test_ota_control_implies_ota_and_adds_confirm(deps):
    tools = {t.name: t for t in await (await _control(deps)).list_tools()}
    assert set(tools) == OTA_TOOLS | {"list_devices", "request_ota_install", "request_app_install",
                                      "request_app_uninstall", "confirm_action"}
    assert tools["request_ota_install"].annotations.readOnlyHint      # step 1 changes nothing
    assert tools["request_app_install"].annotations.readOnlyHint


async def test_install_app_update_two_step(deps, fake):
    await _control(deps)
    _quiet(fake)
    fake.disks = {"Disk C:": (60390, 30000)}
    fake.ota_device_packages = {AGENT_ID: [BBB_OLD, AGENT_CUR]}
    fake.ota_known_types.add("bbb(win,x64,x86)")
    r = await install.request_ota_install(deps, DID, BBB_OLD["pkgName"], reason="user asked")
    assert "confirm_token" in r and fake.ota_installs == []           # nothing sent yet
    assert r["summary"]["kind"] == "app" and r["summary"]["update"] == "bbb 7.8.6 -> 7.8.7"
    assert r["summary"]["readiness"] == "ready"
    done = await actions.confirm_action(deps, r["confirm_token"])
    assert done["status"] == "started" and "wait_for_ota_completion(did=" in done["next_step"]
    assert fake.ota_installs == [{"agentIds": [AGENT_ID], "pkgName": BBB_OLD["pkgName"], "stgId": 3, "pkgOwnerId": 2}]
    with pytest.raises(ToolError):                                    # single use
        await actions.confirm_action(deps, r["confirm_token"])


async def test_install_agent_from_upgrade_info_and_image(deps, fake):
    await _control(deps)
    fake.ota_agent_update = True
    r = await install.request_ota_install(deps, DID, "WISEAgent-v1.5.3-abc.zip")
    assert r["summary"]["kind"] == "agent" and r["summary"]["update"] == "DeviceOn agent 1.5.2 -> 1.5.3"
    assert any("agent restarts" in w for w in r["warnings"])
    await actions.confirm_action(deps, r["confirm_token"])
    assert fake.ota_installs[-1] == {"agentIds": [AGENT_ID], "pkgName": "WISEAgent-v1.5.3-abc.zip",
                                     "stgId": 1, "pkgOwnerId": 0}
    fake.ota_agent_update = False
    _image(fake)
    r = await install.request_ota_install(deps, DID, IMG)
    assert r["summary"]["kind"] == "image" and r["summary"]["update"] == "image 2.0.0 -> 2.1.0"
    assert any("NEW OS IMAGE" in w for w in r["warnings"])
    await actions.confirm_action(deps, r["confirm_token"])
    assert fake.ota_installs[-1] == {"agentIds": [AGENT_ID], "pkgName": IMG, "stgId": 1, "pkgOwnerId": 1}


async def test_install_refuses_unknown_package_and_blocked_device(deps, fake):
    await _control(deps)
    fake.ota_device_packages = {AGENT_ID: [BBB_OLD, AGENT_CUR]}
    with pytest.raises(ToolError, match="not an update this device can install.*bbb"):
        await install.request_ota_install(deps, DID, "evil-v6.6.6-x.zip")
    with pytest.raises(ToolError, match="already installed"):
        await install.request_ota_install(deps, DID, AGENT_CUR["pkgName"])
    fake.ota_known_types.add("bbb(win,x64,x86)")
    fake.ota_install_status = [{"pkgName": "x", "statusCode": "DOWNLOADING", "percent": 40}]
    with pytest.raises(ToolError, match="readiness check is blocked.*running_ota"):
        await install.request_ota_install(deps, DID, BBB_OLD["pkgName"])
    fake.connected = False
    with pytest.raises(ToolError, match="offline"):
        await install.request_ota_install(deps, DID, BBB_OLD["pkgName"])
    assert fake.ota_installs == []


async def test_install_rechecks_at_confirm_and_reports_rejection(deps, fake):
    await _control(deps)
    fake.ota_device_packages = {AGENT_ID: [BBB_OLD]}
    fake.ota_known_types.add("bbb(win,x64,x86)")
    r = await install.request_ota_install(deps, DID, BBB_OLD["pkgName"])
    fake.lock = "OTA: Device is upgrading package..."                 # someone started a job meanwhile
    with pytest.raises(ToolError, match="locked"):
        await actions.confirm_action(deps, r["confirm_token"])
    assert fake.ota_installs == []
    fake.lock = "None"
    r = await install.request_ota_install(deps, DID, BBB_OLD["pkgName"])
    fake.ota_install_result = "DEVICE_PROTECTED"
    done = await actions.confirm_action(deps, r["confirm_token"])
    assert done["status"] == "rejected" and done["error"]["name"] == "DEVICE_PROTECTED"
    assert done["category"] == "precondition" and done["remediation"]


async def test_install_auto_confirm_never_applies_to_images(fake):
    from deviceon_mcp.client import DeviceOnClient
    from deviceon_mcp.confirm_store import ConfirmStore
    from deviceon_mcp.deps import Deps
    from conftest import make_settings
    settings = make_settings(auto_confirm=frozenset({"ota_install"}))
    client = DeviceOnClient(settings, transport=fake.transport())
    d = Deps(settings=settings, client=client, confirm=ConfirmStore(300), sleep=fake.sleep, now_ms=fake.now_ms)
    try:
        await _control(d)
        _quiet(fake)
        fake.disks = {"Disk C:": (60390, 30000)}
        fake.ota_device_packages = {AGENT_ID: [BBB_OLD]}
        fake.ota_known_types.add("bbb(win,x64,x86)")
        r = await install.request_ota_install(d, DID, BBB_OLD["pkgName"])
        assert r["auto_confirmed"] and r["status"] == "started"       # ready app update: runs directly
        _image(fake)
        r = await install.request_ota_install(d, DID, IMG)
        assert "confirm_token" in r and "auto_confirm_skipped" in r   # image: always asks
        assert len(fake.ota_installs) == 1
    finally:
        await client.aclose()


async def test_diagnose_suggests_retry_tool_when_enabled(deps, fake):
    await _control(deps)
    _job(fake, fake.now - 2 * 60 * MIN, "DEPLOY_FAILED", DEPLOY_FAIL_MSG)
    r = await checks.diagnose_ota_failure(deps, DID)
    assert any("request_ota_install" in s for s in r["next_steps"])


def _scripted(deps, fake, script):
    """Each poll (deps.sleep) applies the next state change to the fake."""
    steps = iter(script)

    async def sleep(sec):
        await fake.sleep(sec)
        nxt = next(steps, None)
        if nxt:
            nxt(fake)
    deps.sleep = sleep


def _run(status_code, pct, pkg=PKG):
    return {"pkgName": pkg, "statusCode": status_code, "percent": pct, "ts": 0, "action": "UPGRADE"}


async def test_wait_for_ota_follows_job_to_success(deps, fake):
    fake.ota_install_status = [_run("DOWNLOADING", 13)]
    msgs = []

    async def progress(done, total, msg):
        msgs.append(msg)

    def finish(f):
        f.ota_install_status = []
        _job(f, f.now, "SUCCESS", duration=22_000)

    _scripted(deps, fake, [lambda f: f.ota_install_status.__setitem__(0, _run("DEPLOYING", 80)), finish])
    r = await status.wait_for_ota_completion(deps, DID, PKG, poll_sec=10, progress=progress)
    assert r["finished"] and r["result"] == "success" and r["next_step"] == "Done."
    assert [s["status"] for s in r["steps"]] == ["DOWNLOADING", "DEPLOYING"]
    assert r["waited_sec"] == 20 and "DOWNLOADING 13%" in msgs[0]


async def test_wait_for_ota_job_already_done_and_failure(deps, fake):
    # Finished before the wait started (fast app install): reported at once.
    _job(fake, fake.now - 2 * MIN, "SUCCESS")
    r = await status.wait_for_ota_completion(deps, DID, PKG)
    assert r["result"] == "success" and r["waited_sec"] == 0
    # A failure points at the diagnosis.
    fake.ota_jobs = []
    _job(fake, fake.now - MIN, "DEPLOY_FAILED", DEPLOY_FAIL_MSG)
    r = await status.wait_for_ota_completion(deps, DID, PKG)
    assert r["result"] == "failed" and "diagnose_ota_failure" in r["next_step"]
    assert r["job"]["error"]


async def test_wait_for_ota_survives_image_restart_and_times_out(deps, fake):
    fake.ota_install_status = [_run("DEPLOYING", 50, IMG)]

    def go_offline(f):
        f.ota_install_status = []
        f.connected = False

    def back(f):
        f.connected = True
        _job(f, f.now, "SUCCESS", pkg=IMG)

    # Offline far longer than the result grace period: still waiting, not "no result".
    _scripted(deps, fake, [go_offline] + [None] * 20 + [back])
    r = await status.wait_for_ota_completion(deps, DID, IMG, poll_sec=15)
    assert r["result"] == "success" and r["device"]["online"] and r["offline_sec"] >= 300

    fake.ota_install_status = [_run("DOWNLOADING", 5)]
    _scripted(deps, fake, [])
    r = await status.wait_for_ota_completion(deps, DID, PKG, timeout_sec=60, poll_sec=30)
    assert r["result"] == "timeout" and not r["finished"] and r["last_progress"]["percent"] == 5


async def test_wait_for_ota_nothing_to_follow(deps, fake):
    r = await status.wait_for_ota_completion(deps, DID, PKG, poll_sec=30)
    assert r["result"] == "not_found" and not r["finished"]


# ---- new app installs: list_installable_apps -> request_app_install -> confirm_action ---------

def _app_store(fake):
    fake.ota_apps = {AGENT_ID: [
        {"groupType": "7zip", "ownerId": 5, "kind": "APP", "title": "7-Zip", "descriptionShort": "File archiver",
         "comName": "Igor Pavlov", "icon": "iVBOR..."},
        {"groupType": "HDDPMQ", "ownerId": 1, "kind": "APP", "title": "HDD PMQ", "comName": "Advantech"},
        {"groupType": "factorySoln", "ownerId": 1, "kind": "SOLUTION", "title": "Factory Solution"}]}
    fake.ota_app_storages = {"7zip": [{"stgId": 4, "stgName": "AZURE"}]}
    fake.ota_app_versions = {(4, "7zip"): [
        {"version": "9.20", "platforms": ["win"], "signatures": [True]},
        {"version": "23.01", "platforms": ["win"], "signatures": [True]},
        {"version": "19.00", "platforms": ["win"], "signatures": [False]}]}


async def test_list_installable_apps(deps, fake):
    _app_store(fake)
    r = await apps.list_installable_apps(deps, DID)
    assert [a["app"] for a in r["apps"]] == ["7zip", "factorySoln", "HDDPMQ"]
    assert "icon" not in r["apps"][0] and r["apps"][1]["install"].startswith("Portal only")
    assert any("ota_control" in n for n in r["notes"])           # install tool not enabled here
    r = await apps.list_installable_apps(deps, DID, filter="zip")
    assert [a["title"] for a in r["apps"]] == ["7-Zip"]


async def test_app_install_two_step_newest_version(deps, fake):
    await _control(deps)
    _quiet(fake)
    fake.disks = {"Disk C:": (60390, 30000)}
    _app_store(fake)
    r = await apps.request_app_install(deps, DID, "7-Zip", reason="user asked")
    assert "confirm_token" in r and fake.ota_installs == []
    assert r["summary"]["install"] == "NEW: 7-Zip 23.01" and r["summary"]["storage"] == "AZURE"
    assert r["warnings"][0].startswith("INSTALLS NEW SOFTWARE")
    done = await actions.confirm_action(deps, r["confirm_token"])
    assert done["status"] == "started" and "pkg_name='7zip'" in done["next_step"]
    assert fake.ota_install_paths == ["/rmm/upgradecontrol/devgroup/upgrader"]
    assert fake.ota_installs == [{"agentIds": [AGENT_ID], "gid": [], "groupType": "7zip", "version": "23.01",
                                  "pkgOwnerId": 5, "stgId": 4, "filter": False}]


async def test_app_install_refusals(deps, fake):
    await _control(deps)
    _quiet(fake)
    fake.disks = {"Disk C:": (60390, 30000)}
    _app_store(fake)
    with pytest.raises(ToolError, match="not an app this device can install.*7zip"):
        await apps.request_app_install(deps, DID, "notepad++")
    fake.ota_device_packages = {AGENT_ID: [BBB_OLD]}
    with pytest.raises(ToolError, match="already installed.*request_ota_install"):
        await apps.request_app_install(deps, DID, "bbb")
    with pytest.raises(ToolError, match="SOLUTION package; install it from the Portal"):
        await apps.request_app_install(deps, DID, "factorySoln")
    with pytest.raises(ToolError, match="version 1.0 .*not found. Available: 23.01, 19.00, 9.20"):
        await apps.request_app_install(deps, DID, "7zip", version="1.0")
    r = await apps.request_app_install(deps, DID, "7zip", version="19.00")
    assert any("no package signature" in w for w in r["warnings"])
    assert any("not the newest" in w for w in r["warnings"])
    fake.connected = False
    with pytest.raises(ToolError):
        await apps.request_app_install(deps, DID, "7zip")
    assert fake.ota_installs == []


async def test_app_install_never_auto_confirmed(fake):
    from deviceon_mcp.client import DeviceOnClient
    from deviceon_mcp.confirm_store import ConfirmStore
    from deviceon_mcp.deps import Deps
    from conftest import make_settings
    settings = make_settings(auto_confirm=frozenset({"ota_install", "app_install"}))
    client = DeviceOnClient(settings, transport=fake.transport())
    d = Deps(settings=settings, client=client, confirm=ConfirmStore(300), sleep=fake.sleep, now_ms=fake.now_ms)
    try:
        await _control(d)
        _quiet(fake)
        fake.disks = {"Disk C:": (60390, 30000)}
        _app_store(fake)
        r = await apps.request_app_install(d, DID, "7zip")
        assert "confirm_token" in r and fake.ota_installs == []
    finally:
        await client.aclose()


async def test_wait_matches_new_app_by_type(deps, fake):
    fake.ota_install_status = [{"pkgName": "7zip(win,x64)-23.01.zip", "pkgType": "7zip(win,x64)",
                                "statusCode": "DOWNLOADING", "percent": 40, "ts": 0}]

    def finish(f):
        f.ota_install_status = []
        _job(f, f.now, "SUCCESS", pkg="7zip(win,x64)-23.01.zip")

    _scripted(deps, fake, [finish])
    r = await status.wait_for_ota_completion(deps, DID, "7zip", poll_sec=10)
    assert r["result"] == "success" and r["steps"][0]["status"] == "DOWNLOADING"


# ---- uninstall: list_installed_apps -> request_app_uninstall -> confirm_action ----------------

async def test_list_installed_apps(deps, fake):
    fake.ota_device_packages = {AGENT_ID: [{**BBB_OLD, "removable": True}, {**AGENT_CUR, "removable": True}]}
    r = await apps.list_installed_apps(deps, DID)
    bbb, agent = r["apps"][0], r["apps"][1]
    assert bbb["title"] == "bbb" and bbb["removable"] and bbb["update_available"]
    assert agent["is_agent"] and not agent["removable"]              # never offered for removal


async def test_app_uninstall_two_step(deps, fake):
    await _control(deps)
    fake.ota_device_packages = {AGENT_ID: [{**BBB_OLD, "removable": True}]}
    r = await apps.request_app_uninstall(deps, DID, "bbb", reason="test package")
    assert "confirm_token" in r and fake.ota_installs == []
    assert r["summary"]["uninstall"] == "bbb 7.8.6" and r["warnings"][0].startswith("REMOVES bbb")
    done = await actions.confirm_action(deps, r["confirm_token"])
    assert done["status"] == "started" and "wait_for_ota_completion(did=" in done["next_step"]
    assert fake.ota_install_paths == ["DELETE /rmm/upgradecontrol/upgrader"]
    assert fake.ota_installs == [{"agentIds": [AGENT_ID], "stgId": 3, "pkgOwnerId": 2,
                                  "pkgName": BBB_OLD["installedPkgName"]}]


async def test_app_uninstall_refusals(deps, fake):
    await _control(deps)
    fake.ota_device_packages = {AGENT_ID: [BBB_OLD, {**AGENT_CUR, "removable": True}]}
    with pytest.raises(ToolError, match="not installed through DeviceOn.*bbb"):
        await apps.request_app_uninstall(deps, DID, "7zip")
    with pytest.raises(ToolError, match="not removable"):
        await apps.request_app_uninstall(deps, DID, "bbb")
    with pytest.raises(ToolError, match="agent cannot be uninstalled"):
        await apps.request_app_uninstall(deps, DID, "DeviceOn Agent")
    fake.ota_device_packages = {AGENT_ID: [{**BBB_OLD, "removable": True}]}
    fake.lock = "OTA: Device is upgrading package..."
    with pytest.raises(ToolError, match="locked"):
        await apps.request_app_uninstall(deps, DID, "bbb")
    fake.lock = "None"
    fake.connected = False
    with pytest.raises(ToolError):
        await apps.request_app_uninstall(deps, DID, "bbb")
    assert fake.ota_installs == []


async def test_app_uninstall_never_auto_confirmed(fake):
    from deviceon_mcp.client import DeviceOnClient
    from deviceon_mcp.confirm_store import ConfirmStore
    from deviceon_mcp.deps import Deps
    from conftest import make_settings
    settings = make_settings(auto_confirm=frozenset({"app_uninstall"}))
    client = DeviceOnClient(settings, transport=fake.transport())
    d = Deps(settings=settings, client=client, confirm=ConfirmStore(300), sleep=fake.sleep, now_ms=fake.now_ms)
    try:
        await _control(d)
        fake.ota_device_packages = {AGENT_ID: [{**BBB_OLD, "removable": True}]}
        r = await apps.request_app_uninstall(d, DID, "bbb")
        assert "confirm_token" in r and fake.ota_installs == []
    finally:
        await client.aclose()


OEM_INFO = """[General]
Manufacturer: Advantech, Inc.
Support_URL: www.advantech.com
[AIM_Linux_Release]
Platform_Name: NVIDIA
Chip_Name: AGX-THOR, AGX-THOR-T4000
Product_Name: AIR075A1
Ram_Size: THOR-128G, T4000-64G
OS_Distro: UBUNTU24.04-JP7.2
Dailybuild_Image_Version: V39
Officialbuild_Image_Version: V0.2.0
Kernel_Version: KERNEL-6.8.12
Storage: NVME, USB
Build_Date: 2026-09-02
"""


def test_parse_oem_info():
    from deviceon_mcp.tools.ota.device_image import parse_oem_info
    raw = parse_oem_info(OEM_INFO)
    assert raw["OS_Distro"] == "UBUNTU24.04-JP7.2" and raw["Officialbuild_Image_Version"] == "V0.2.0"
    assert raw["Support_URL"] == "www.advantech.com" and raw["Ram_Size"] == "THOR-128G, T4000-64G"


async def test_os_image_is_read_from_oem_info_on_linux(deps, fake):
    """upgradeimg.current_version is a package's base version (here a test package's '36.3'), not the
    image the device runs; get_ota_status reads /etc/OEMInfo.ini instead."""
    fake.ostype = "Ubuntu 24.04.4 LTS"
    fake.ota_image = {"platform": "Jetson", "current_version": "36.3", "upgrade": True, "packages": []}
    deps.terminal.system_output = "__DOMCP_OEMINFO__\n" + OEM_INFO
    r = await status.get_ota_status(deps, DID)
    img = r["device"]["os_image"]
    assert img["version"] == "UBUNTU24.04-JP7.2 V0.2.0"
    assert img["dailybuild_version"] == "V39" and img["build_date"] == "2026-09-02"
    assert "cat /etc/OEMInfo.ini" in deps.terminal.calls[-1]


async def test_os_image_missing_file_and_windows(deps, fake):
    fake.ostype = "Ubuntu 22.04"
    deps.terminal.system_output = "__DOMCP_OEMINFO__\ncat: /etc/OEMInfo.ini: No such file or directory"
    r = await status.get_ota_status(deps, DID)
    assert "missing or empty" in r["device"]["os_image"]["error"]
    fake.ostype = "Windows 10 Enterprise"
    r = await status.get_ota_status(deps, DID)
    assert "os_image" not in r["device"]


def test_waiting_job_is_explained():
    # The REST filter translates '#TK#DEPLOYING#TK#' ('Deploying', or another language): judged by the job's age.
    now = 1_800_000_000_000
    for msg in ("Deploying", "部署中", "#TK#DEPLOYING#TK#"):
        item = status.history_item({"sessionId": 1950, "otaTs": now - 5_000, "otaAct": "Uninstall",
                                    "pkgName": "p.zip", "errorCode": "WAIT_RESULT", "errorMsg": msg}, now)
        assert item["result"] == "no_result_yet" and "asynchronously" in item["note"]
    old = status.history_item({"sessionId": 1, "otaTs": now - 25 * 3600_000, "errorCode": "WAIT_RESULT",
                               "errorMsg": "Record is not exist"}, now)
    assert old["result"] == "no_result_recorded" and "lost" in old["note"]


async def test_wait_does_not_stop_on_a_fresh_job_without_result(deps, fake):
    # Right after the request: the job is in the summary as WAIT_RESULT 'Deploying' and the status table is
    # still empty. That is not a result; keep following the job (a trial once ended here after 1 s).
    _job(fake, fake.now, "WAIT_RESULT", "Deploying")

    def downloading(f):
        f.ota_install_status = [_run("DOWNLOADING", 55)]

    def finish(f):
        f.ota_install_status = []
        f.ota_jobs = []
        _job(f, f.now, "SUCCESS", duration=17_000)

    _scripted(deps, fake, [downloading, finish])
    r = await status.wait_for_ota_completion(deps, DID, PKG, poll_sec=10)
    assert r["result"] == "success" and r["waited_sec"] == 20
    assert [s["status"] for s in r["steps"]] == ["DOWNLOADING"]
