"""Tests of the read-only 'ota' toolset against the fake backend.

Response shapes follow the backend source (com.rest.ota, OTALib InformationsFromDB,
DeviceUpgradeEventHandler, DeviceGroupMgmt.getDeviceUpgradeImageData), read 2026-12.
"""

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from deviceon_mcp.tools import register_toolsets
from deviceon_mcp.tools.ota import checks, codes, status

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
    assert d["image"]["current_version"] == "2.0.0"
    assert d["image"]["installable_packages"] == [{"pkg_name": IMG, "target_version": "2.1.0", "verified_package": True,
                                                   "validated_at": "2026-11-30 08:00:00.0"}]
    fake.ota_agent_update = False
    assert (await status.list_ota_candidates(deps, kind="agent"))["candidates"] == 0
    assert (await status.list_ota_candidates(deps, kind="image"))["candidates"] == 1
    with pytest.raises(ToolError):
        await status.list_ota_candidates(deps, kind="bios")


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


# ---- registration -------------------------------------------------------------------------

OTA_TOOLS = {"list_ota_candidates", "list_installable_devices", "get_ota_status", "get_ota_batch_result",
             "check_ota_readiness", "diagnose_ota_failure"}


async def test_ota_toolset_is_read_only(deps):
    mcp = FastMCP("t")
    register_toolsets(mcp, deps, ("ota",))
    tools = {t.name: t for t in await mcp.list_tools()}
    assert set(tools) == OTA_TOOLS | {"list_devices"}       # no confirm_action: nothing to confirm
    assert all(tools[n].annotations.readOnlyHint for n in OTA_TOOLS)
    out = await mcp.call_tool("check_ota_readiness", {"did": DID})
    assert out
