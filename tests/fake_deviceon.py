"""In-process fake of the DeviceOn Portal REST API for tests.

Simulates one device whose CPU spikes to ~92% for 60 s every 180 s, caused by a
'python3' process (pid 4321). Responses follow the shapes in the WebApp apidoc and
the storage behaviour verified in the backend source:

- Periodic auto-report (every 60 s) carries only "System Monitor Info" and lands in
  plugin_latest_raw_data (GET /processes, latestdata?source=autoreport).
- PUT /devicectrl/intermittent_report makes the agent upload the FULL plugin every
  `interval` s for `timeout` s into plugin_live_data (latestdata without sensorId).
- plugin_live_data keeps the last upload forever: it starts with a stale snapshot
  from 3 hours ago, in which the stress process shows 0% CPU.
"""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs

import httpx

from deviceon_mcp.senml import flatten_sensors

DID = 7
AGENT_ID = "00000001-0000-0000-0000-000BAB578433"
STEP_MS = 5_000
PERIODIC_MS = 60_000
PERIOD_MS = 180_000
HIGH_MS = 60_000
STRESS_PID = 4321
STRESS_NAME = "python3"
# memory scenario: a scheduled job that grows to 4 GB, holds, exits; new pid every run
LEAK_NAME = "mem_leak.exe"
LEAK_PID_BASE = 5000
LEAK_PEAK_MB = 4096
LEAK_GROW_MS = 60_000
LEAK_HOLD_MS = 30_000
# Wake-on-LAN relay on the same /23 but a different /24 (like 172.22.12.255 / 172.22.13.77 on the real LAN)
RELAY_DID = 8
RELAY_AGENT_ID = "00000001-0000-0000-0000-0000000000AA"


def _arrays_as_groups(obj):
    """HDDMonitor keeps groups in arrays ("DiskInfo": [{"bn": "Disk C:", "e": [...]}]); DeviceOn still
    addresses them as /DiskInfo/Disk C:/... . Turn such arrays into nested groups for flatten_sensors."""
    if isinstance(obj, dict):
        return {k: _arrays_as_groups(v) for k, v in obj.items()}
    if isinstance(obj, list) and obj and all(isinstance(i, dict) and i.get("bn") for i in obj):
        return {i["bn"]: _arrays_as_groups(i) for i in obj}
    return obj


def _e(name, value):
    if isinstance(value, bool):
        return {"n": name, "bv": value}
    if isinstance(value, str):
        return {"n": name, "sv": value}
    return {"n": name, "v": value}


class FakeDeviceOn:
    def __init__(self, start_ms: int = 1_800_000_000_000):
        self.start = start_ms
        self.now = start_ms
        self.killed: list[int] = []
        self.stress_pid = STRESS_PID
        self.stress_name = STRESS_NAME
        self.requests: list[httpx.Request] = []
        # intermittent report state / knobs
        self.live_until = 0
        self.live_interval_ms = 2_000
        self.intermittent_calls: list[dict] = []
        self.fail_intermittent = False   # portal rejects the request (e.g. 403 no GetSensor)
        self.agent_ignores_live = False  # request accepted but agent never uploads
        self.ignore_kill = False         # kill acknowledged but process keeps running
        self.connected = True
        self.scenario = "cpu"            # "cpu": python3 CPU spikes; "memory": scheduled mem_leak.exe
        self.hide_leak = False           # memory scenario: agent does not list mem_leak (e.g. a service)
        # control toolset state (shapes from PowerAPIDOC, ScreenshotAPIDOC, KVMAPIDOC, Protection/RecoveryAPIDOC)
        self.power_functions = "wol,shutdown,restart"   # what DESKTOP-MT3CC6E reports
        self.power_calls: list[dict] = []
        self.screenshot_login: bool | None = True
        self.screenshot_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        self.set_data_calls: list[dict] = []
        self.modbus = {"/Coils/LED0": False, "/Discrete Inputs/Input0": True, "/Holding Registers/Data0": 5}
        # HDDMonitor DiskInfo, MB (shape of DESKTOP-MT3CC6E / nvorinnxafer750a1, 2026-11-25)
        self.disks = {"Disk C:": (60390, 4777), "Disk D:": (476809, 467131)}
        self.drive_health = 88
        # DeviceOn events: dicts shaped like GET /v1/events/devices items, plus "_cat" = CategoryType label
        self.events: list[dict] = []
        self.event_queries: list[dict] = []
        # NetMonitor (shapes from DESKTOP-MT3CC6E / wun-NB141205 / nvorinnxafer750a1, 2026-11-25).
        # Ethernet 2: 1 Gbps link; download = recv_mbps(t). The live copy is a day old until an
        # intermittent report for NetMonitor refreshes it.
        self.net_live_until = 0
        self.net_live_interval_ms = 2000
        self.net_recv_mbps = lambda t_ms: 850.0 if (t_ms // 6000) % 2 else 150.0
        self.net_has_full_data = True
        self.kvm_calls: list[dict] = []
        self.protection = {"enable": False, "installed": True, "activated": True, "expired": False, "status": "Connected",
                           "lock": "None", "functionList": "protect,unprotect,remoteinstall,remoteupdate,remoteactivate"}
        self.recovery = {"installed": True, "activated": True, "expired": False, "asz": True, "status": "Connected",
                         "lock": "None", "functionList": "backup,recovery,remoteinstall,remoteupdate,remoteactivate"}
        self.remote_backup = False
        self.protection_calls: list[dict] = []
        self.recovery_calls: list[dict] = []
        # remote execution: Launch Remote Process + device log
        self.ostype = "Windows 10 Enterprise"
        self.launches: list[dict] = []
        self.launch_result = True          # False: agent refuses (e.g. nobody logged on)
        self.devlog_error = ""             # e.g. "500:Copyfile fail : Syntax or usage error (&d)"
        self.devlog_requests: list[dict] = []
        # Wake-on-LAN (DeviceMgmt.editWOL) and the relay device
        self.wolmode = 2
        self.wolrepeater = RELAY_AGENT_ID
        self.wol_calls: list[dict] = []
        self.relay_connected = True
        self.online_at: int | None = None   # offline device comes back at this fake time (after WOL)
        self.scenario_pressure_until: int | None = None   # memory climbs to 92 % until this time, then no data
        # Rule engine (RuleEngineMgmt / RuleEngineBean): rules shared by devices, newest per sensor wins
        self.rule_engines: dict[int, dict] = {}       # id -> {plugin, sensorId, rule (agentId -> placeholder), ts}
        self.rule_devices: list[dict] = []            # [{rule_id, agent_id, apply_ts}]
        self.rule_calls: list[tuple[str, dict]] = []
        self._next_rule_id = 400
        # OTA (com.rest.ota + DeviceGroupMgmt upgrade fields), shapes from the backend source (2026-12)
        self.lock = "None"
        self.agent_version = "1.5.2"
        self.ota_agent_update = False
        self.ota_image: dict | None = None         # upgradeimg object of the device list entry
        self.ota_install_status: list[dict] = []   # UpgradeStatusInfo items (bydevice/install/status)
        self.ota_last_failed: list[dict] | int = []   # items, or an HTTP status to fail with
        self.ota_jobs: list[dict] = []             # OtaDeviceInfo items (bydevice/summary), newest first
        self.ota_summary_status = 200
        self.ota_batches: dict[int, list[dict]] = {}   # session -> OtaBatchResultInfo items
        self.ota_installable: dict[int, list[str]] = {1: [AGENT_ID]}   # gid -> agent ids offered
        self.ota_known_types = {"WISEAgent", "BIOS", "OSImage"}
        self.ota_schedules: list[dict] = []
        # Live newPackageCnt per agent id (otadevicemanager/group/{gid}/devices); may disagree with
        # the cached upgradeapp flag, which the fake always reports as False.
        self.ota_new_pkg_cnt: dict[str, int] = {}
        self.ota_group_devices_status = 200
        # packagecontrol/device/packages/install items per agent id (PackageToDeviceInfo)
        self.ota_device_packages: dict[str, list[dict]] = {}
        self.ota_device_packages_status = 200
        # POST upgradecontrol/upgrader: bodies received, and a forced errorCode (None = compute like the server)
        self.ota_installs: list[dict] = []
        self.ota_install_result: str | None = None
        self.ota_install_paths: list[str] = []
        # App Store: installable apps per agent id (PackageAppBrickInfo), storages and versions per groupType
        self.ota_apps: dict[str, list[dict]] = {}
        self.ota_app_storages: dict[str, list[dict]] = {}
        self.ota_app_versions: dict[tuple[int, str], list[dict]] = {}
        # App Store page (packagecontrol/package/app/brick): PackageAppBrickInfo rows, newest first
        self.store_apps: list[dict] = []
        self.ota_agent_pkg = {"stgId": 1, "pkgVersion": "1.5.3", "pkgName": "WISEAgent-v1.5.3-abc.zip"}
        self.ota_image_pkgs: list[dict] = []       # packagecontrol/image/packages rows (PackageMetadataInfo)
        self.ota_requests: list[tuple[str, dict, str | None]] = []   # (path, query, Timeout header)
        # App Store publishing (Add App): Portal choices, uploads and App Store entries received
        self.pub_storages = [{"id": 1, "storageName": "Master", "protocol": "Azure", "master": True},
                             {"id": 2, "storageName": "Factory Repo", "protocol": "FTP", "master": False}]
        # like a real server: the Windows x64 tag also contains x86; Linux tags per distro release
        self.pub_tags = [{"tag": "win,x64,x86", "title": "Windows (x64)", "deviceInfos": [{"agentId": AGENT_ID}]},
                         {"tag": "win,x86", "title": "Windows (x86)", "deviceInfos": []},
                         {"tag": "ubuntu20.04,x64", "title": "Ubuntu 20 (x86_64)", "deviceInfos": []},
                         {"tag": "ubuntu22.04,x64", "title": "Ubuntu 22 (x86_64)", "deviceInfos": []},
                         {"tag": "aarch64,arm,ubuntu20.04", "title": "Ubuntu 20 (aarch64)", "deviceInfos": []},
                         {"tag": "centos7.7.1908,x64", "title": "CentOS 7 (x86_64)", "deviceInfos": []}]
        self.pub_categories = [{"pcid": 1, "parentId": 0, "category": "tools", "title": "Tools", "description": "",
                                "list": [{"pcid": 2, "parentId": 1, "category": "editor", "title": "Editor",
                                          "list": []}]}]
        self.pub_companies = [{"pcid": 5, "name": "Advantech", "website": "https://www.advantech.com"}]
        self.pub_contacts = [{"cid": 9, "name": "Support Desk", "mail": "support@example.com", "canDel": False},
                             {"cid": 10, "name": "Other", "mail": "other@example.com", "canDel": True}]
        self.pub_used_types = {"WISEAgent"}
        self.pub_uploads: list[dict] = []          # {"stgId", "name", "content"}
        self.pub_upload_result: str | None = None  # forced errorCode of POST packagecontrol/package
        self.pub_parse_error: str | None = None    # errorCode the async parse ends with (None = validate the zip)
        self.pub_status_calls = 0
        self.pub_details: list[dict] = []          # multipart parts of POST package/detail
        self.pub_apps: dict[str, dict] = {}        # groupType -> PackageAppInfo (GET package/app)
        self.pub_patches: list[tuple[dict, dict]] = []   # (query, multipart parts) of PATCH package/detail
        self.pub_pkgs: dict[str, list[dict]] = {}   # groupType -> package files (bytype/package: pkgName, pkgVersion)
        self.pub_schedules: dict[str, int] = {}     # groupType -> OTA schedule count
        self.pub_deletes: list[tuple[str, dict]] = []    # (path, params) of DELETE requests
        self.pub_delete_ignored = False            # server answers success but deletes nothing (other owner)
        self.pub_delete_status_calls = 0

    # -- simulated signal -----------------------------------------------
    def alive(self) -> bool:
        return self.stress_pid not in self.killed

    def in_peak(self, t_ms: int) -> bool:
        return self.scenario == "cpu" and self.alive() and (t_ms % PERIOD_MS) < HIGH_MS

    def leak(self, t_ms: int) -> tuple[int, float] | None:
        """(pid, MB) of the running mem_leak.exe at t, or None between runs."""
        if self.scenario != "memory":
            return None
        phase = t_ms % PERIOD_MS
        if phase >= LEAK_GROW_MS + LEAK_HOLD_MS:
            return None
        mb = LEAK_PEAK_MB * min(1.0, phase / LEAK_GROW_MS)
        return LEAK_PID_BASE + t_ms // PERIOD_MS % 1000, mb

    def mem_used_mb(self, t_ms: int) -> float:
        jitter = (t_ms // STEP_MS) % 3 * 20
        lk = self.leak(t_ms)
        return 6144 + jitter + (lk[1] if lk else 0)

    def system_cpu(self, t_ms: int) -> float:
        jitter = (t_ms // STEP_MS) % 3  # deterministic small noise
        return (90.0 + jitter) if self.in_peak(t_ms) else (7.0 + jitter)

    # -- clock helpers for Deps -----------------------------------------
    def now_ms(self) -> int:
        return self.now

    async def sleep(self, sec: float) -> None:
        self.now += int(sec * 1000)

    # -- HTTP -------------------------------------------------------------
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if not req.headers.get("Authorization", "").startswith(("Basic ", "Bearer ")):
            return httpx.Response(403, json={"error": "no auth"})
        path = req.url.path
        q = {k: v[0] for k, v in parse_qs(req.url.query.decode()).items()}
        if req.method == "GET" and path == "/rmm/v1/devicegroups/devices":
            return self._devices(q)
        if req.method == "GET" and path == f"/rmm/v1/devices/{DID}":
            return httpx.Response(200, json={"total": 1, "devices": [self._device()]})
        if req.method == "GET" and path == f"/rmm/v1/devices/{RELAY_DID}":
            return httpx.Response(200, json={"total": 1, "devices": [self._relay()]})
        if req.method == "PATCH" and path == "/rmm/v1/devices/wol":
            body = json.loads(req.content)
            dev = body["devices"][0]
            assert isinstance(dev["did"], int) and isinstance(dev["wolmode"], int) and isinstance(dev["wolrepeater"], str)
            self.wol_calls.append(body)
            if dev["did"] == DID:
                self.wolmode, self.wolrepeater = dev["wolmode"], dev["wolrepeater"]
            return httpx.Response(200, json={"result": True})
        if req.method == "GET" and path.startswith("/rmm/v1/devices/") and "/upgrade-info/" not in path:
            return httpx.Response(404, json={"errorCode": 1})
        if req.method == "GET" and path == f"/rmm/v1/data/devices/{DID}/histdata":
            return self._histdata(q)
        if req.method == "GET" and path == f"/rmm/v1/data/devices/{DID}/latestdata":
            return self._latest(q)
        if req.method == "GET" and path == f"/rmm/v1/processes/devices/{DID}":
            # Real endpoint: periodic raw row only -> no process list
            return httpx.Response(200, json={"ProcessMonitor": self._periodic_pm()})
        if req.method == "PUT" and path == "/rmm/v1/devicectrl/intermittent_report":
            return self._intermittent(json.loads(req.content))
        if req.method == "PUT" and path == "/rmm/v1/processes":
            body = json.loads(req.content)
            assert body["action"] == "kill" and body["did"] == DID
            if not self.ignore_kill:
                self.killed.extend(body["pids"])
            return httpx.Response(200, json={"result": True})
        control = self._control(req, path, q)
        if control is not None:
            return control
        return httpx.Response(404, json={"error": f"unhandled {req.method} {path}"})

    def _control(self, req: httpx.Request, path: str, q: dict) -> httpx.Response | None:
        is_json = req.content and not req.headers.get("Content-Type", "").startswith("multipart/")
        body = json.loads(req.content) if is_json else {}
        m = req.method
        if m == "GET" and path == f"/rmm/v1/power/devices/{DID}":
            return httpx.Response(200, json={"total": 1, "devices": [
                {"agentId": AGENT_ID, "functionList": self.power_functions, "did": DID}]})
        if m == "PUT" and path == "/rmm/v1/power/device":
            assert isinstance(body["did"], int), body
            self.power_calls.append(body)
            return httpx.Response(200, json={"result": True})
        if m == "GET" and path == f"/rmm/v1/screenshot/devices/{DID}":
            assert q.get("resType") == "base64", q
            if self.screenshot_login is False:
                return httpx.Response(200, json={"result": {"login": False}})
            return httpx.Response(200, json={"result": {
                "picBase64": base64.b64encode(self.screenshot_bytes).decode(), "login": True}})
        if m == "PUT" and path == "/rmm/v1/devicectrl/data":
            assert body["agentId"] == AGENT_ID, body
            self.set_data_calls.append(body)
            items = []
            for e in body["sensorIds"]:
                value = e.get("bv", e.get("v", e.get("sv")))
                if e["n"] in self.modbus:
                    self.modbus[e["n"]] = value
                items.append({"sv": "Success", "sensorPath": body["plugin"] + e["n"], "statusCode": 200, "ts": self.now})
            return httpx.Response(200, json={"items": items})
        if m == "POST" and path == "/rmm/v1/kvm":
            assert body["agentid"] == AGENT_ID and body["mode"] in (1, 3), body
            self.kvm_calls.append(body)
            return httpx.Response(200, json={"KVMmode": "default", "port": 6082, "IP": "kvm.deviceon.test"})
        for name, info, calls in (("protection", self.protection, self.protection_calls),
                                  ("recovery", self.recovery, self.recovery_calls)):
            if m == "GET" and path == f"/rmm/v1/{name}/devices/{DID}":
                return httpx.Response(200, json={"total": 1, "devices": [{**info, "agentId": AGENT_ID, "did": DID}]})
            if m == "PUT" and path == f"/rmm/v1/{name}/device":
                assert isinstance(body["did"], int) and isinstance(body.get("asz", 0), int), body
                calls.append(body)
                return httpx.Response(200, json={"result": True})
        if m == "GET" and path == f"/rmm/v1/recovery/devices/remote/backup/{AGENT_ID}":
            return httpx.Response(200, json={"result": self.remote_backup})
        if m == "GET" and path == "/rmm/v1/devlog":
            return httpx.Response(200, json={"eventTypes": ["Application", "System", "Windows PowerShell"]})
        if m == "POST" and path == "/rmm/v1/processes":
            assert body["agentId"] == AGENT_ID and isinstance(body["hidden"], bool), body
            self.launches.append(body)
            # the real agent rejects args longer than ~260 chars
            return httpx.Response(200, json={"result": self.launch_result and len(body["arg"]) <= 260})
        if m == "POST" and path == "/rmm/v1/devlog/requests":
            self.devlog_requests.append(body)
            return httpx.Response(200, json={"result": True})
        if m == "GET" and path == "/rmm/v1/devlog/requests":
            data = [{"id": i + 1, "event": r["event"], "requestTime": self.now, "responseTime": "2026-11-18T08:28:34Z",
                     "error": self.devlog_error} for i, r in enumerate(self.devlog_requests)][::-1]
            return httpx.Response(200, json={"total": len(data), "data": data})
        rules = self._rules(m, path, q, body)
        if rules is not None:
            return rules
        ota = self._ota(req, m, path, q)
        if ota is not None:
            return ota
        pub = self._publish(req, m, path, q)
        if pub is not None:
            return pub
        if m == "GET" and path == "/rmm/v1/events/devices":
            return self._events(q)
        if m == "GET" and path.startswith("/rmm/v1/devlog/requests/"):
            return httpx.Response(200, content=b"line one\nline two\n", headers={"content-type": "application/octet-stream"})
        return None

    # -- events (EventMgmt.getDeviceEvents) -----------------------------------
    def add_event(self, ts: int, severity: str, cat: str, subtype: str, message: str, ext: dict | None = None) -> None:
        self.events.append({"unix_ts": ts, "severity": severity.capitalize(), "severity_code": severity.upper(),
                            "_cat": cat, "category": cat.replace("_", " ").title() + " Category",
                            "subtype": subtype, "message": message, "extMsg": json.dumps(ext) if ext else "none",
                            "agent_id": AGENT_ID, "agent_name": "Line-B-AOI-03", "type": "Device",
                            "account_id": 0, "account_name": "none", "sessionid": "none"})

    def _events(self, q: dict) -> httpx.Response:
        self.event_queries.append(q)
        if not q.get("beginTs") or not q.get("endTs"):
            return httpx.Response(400, json={"errorCode": 1, "description": "beginTs / endTs"})
        if not q.get("agentId") or not (q.get("amount") or (q.get("pageSize") and q.get("no"))):
            return httpx.Response(400, json={"errorCode": 1})
        fmt = "%Y-%m-%d %H:%M:%S.%f"
        begin = int(datetime.strptime(q["beginTs"], fmt).replace(tzinfo=timezone.utc).timestamp() * 1000)
        end = int(datetime.strptime(q["endTs"], fmt).replace(tzinfo=timezone.utc).timestamp() * 1000)
        cats = q["category"].split("|") if q.get("category") else None
        out = [e for e in self.events
               if e["agent_id"] in q["agentId"].split("|") and begin <= e["unix_ts"] < end
               and (not q.get("severity") or e["severity_code"] == q["severity"].upper())
               and (cats is None or e["_cat"] in cats)
               and (not q.get("like_condition") or re.search(q["like_condition"], e[q["like_field"]], re.I))]
        out.sort(key=lambda e: e["unix_ts"], reverse=q.get("orderType") == "DESC")
        out = [{k: v for k, v in e.items() if k != "_cat"} for e in out[: int(q["amount"])]]
        return httpx.Response(200, json={"total": len(out), "events": out})

    # -- OTA ----------------------------------------------------------------
    def add_ota_event(self, ts: int, severity: str, subtype: str, pkg: str, stage: str,
                      error_text: str = "Success", errno: int | None = None, sw_result: str = "") -> None:
        """An OTA result event exactly as DeviceUpgradeEventHandler.handleEvent writes it."""
        msg = (f"{pkg} #TK#{stage} finished#TK##TK#. Result:#TK# "
               + (f"({errno})" if errno is not None else "") + f"#TK#{error_text}#TK##TK#.#TK#")
        if sw_result:
            msg += "\n" + sw_result
        self.add_event(ts, severity, "OTA", subtype, msg)

    def _ota(self, req: httpx.Request, m: str, path: str, q: dict) -> httpx.Response | None:
        if (m == "POST" and path in ("/rmm/upgradecontrol/upgrader", "/rmm/upgradecontrol/devgroup/upgrader")) \
                or (m == "DELETE" and path == "/rmm/upgradecontrol/upgrader"):
            body = json.loads(req.content or b"{}")
            # checkUpgraderInputArgument: exactly one of pkgName / (groupType + version)
            if m == "POST" and bool(body.get("pkgName")) == bool(body.get("groupType") and body.get("version")):
                return httpx.Response(400, json={"error": "Invalid argument"})
            self.ota_installs.append(body)
            self.ota_install_paths.append(path if m == "POST" else f"DELETE {path}")
            # Like UpgradeControllerExt.UpgradeUnifyOprt: offline / protected / locked are refused per device.
            code = self.ota_install_result or (
                "DEVICE_OFFLINE" if not self.is_connected() else
                "DEVICE_LOCKED" if self.lock not in (None, "", "None") else "SUCCESS")
            rows = [{"agentId": a, "name": "Line-B-AOI-03", "errorCode": code,
                     "oprtRetMsg": "Success" if code == "SUCCESS" else code.replace("_", " ").title()}
                    for a in body.get("agentIds", [])]
            return httpx.Response(200, json={"total": len(rows), "e": rows})
        mm = re.fullmatch(r"/rmm/v1/devices/upgrade-info/(.+)", path)
        if m == "GET" and mm:
            if mm.group(1) == AGENT_ID and self.ota_agent_update:
                return httpx.Response(200, json=self.ota_agent_pkg)
            return httpx.Response(200, json={})
        if m != "GET":
            return None
        coat = lambda items: httpx.Response(200, json={"total": len(items), "e": items})  # noqa: E731
        if path.startswith("/rmm/upgradecontrol/") or path.startswith("/rmm/schedulecontrol/") \
                or path.startswith("/rmm/otadevicemanager/"):
            self.ota_requests.append((path, q, req.headers.get("Timeout")))
        if path == "/rmm/upgradecontrol/bydevice/install/status":
            return coat(self.ota_install_status if q.get("agentId") == AGENT_ID else [])
        if path == "/rmm/upgradecontrol/bydevice/lastfailed/upgradestatus":
            if isinstance(self.ota_last_failed, int):
                return httpx.Response(self.ota_last_failed, text="java.lang.ArrayIndexOutOfBoundsException")
            return coat(self.ota_last_failed)
        if path == "/rmm/upgradecontrol/bydevice/summary":
            if self.ota_summary_status != 200:
                return httpx.Response(self.ota_summary_status, json={"error": "Unknown error"})
            if not (q.get("agentId") and q.get("beginTs") and q.get("endTs")):
                return httpx.Response(400, json={"error": "Invalid argument"})
            jobs = self.ota_jobs if q["agentId"] == AGENT_ID else []
            n = int(q.get("obtainCnt", 30))
            return httpx.Response(200, json={"total": len(jobs), "e": jobs[:n] or None})
        if path == "/rmm/upgradecontrol/summary/detail":
            rows = self.ota_batches.get(int(q["session"]), [])
            ok = q.get("success", "true") == "true"
            rows = [r for r in rows if (r["errorCode"] == "SUCCESS") == ok]
            return httpx.Response(200, json={"total": len(rows), "e": rows})
        mm = re.fullmatch(r"/rmm/otadevicemanager/group/(\d+)/devices/caninstall", path)
        if mm:
            if bool(q.get("pkgName")) == bool(q.get("groupType")):
                return httpx.Response(400, json={"errorCode": 1001})
            ptype = q.get("groupType") or q["pkgName"].split("-")[0]
            if ptype not in self.ota_known_types:
                return httpx.Response(400, json={"errorCode": 1001})
            gid = int(mm.group(1))
            rows = [{"did": DID, "agentid": a, "name": "Line-B-AOI-03", "installable": True}
                    for a in self.ota_installable.get(gid, []) if self.is_connected()]
            return coat(rows)
        mm = re.fullmatch(r"/rmm/otadevicemanager/group/(\d+)/devices", path)
        if mm:
            if self.ota_group_devices_status != 200:
                return httpx.Response(self.ota_group_devices_status, json={"errorCode": 1100})
            rows = [{"did": d["did"], "agentId": d["agentId"], "name": d["name"], "online": d["connected"],
                     "version": d.get("version"), "inProcess": {"downloadCnt": 0, "deployCnt": 0},
                     "software": {"available": 3, "total": 3}, "schedule": {"downloadCnt": 0, "deployCnt": 0},
                     "packageCnt": 0, "newPackageCnt": self.ota_new_pkg_cnt.get(
                         d["agentId"], sum(p["versionIsMax"] is False
                                           for p in self.ota_device_packages.get(d["agentId"], [])))}
                    for d in (self._device(), self._relay()) if int(mm.group(1)) == 1]
            return httpx.Response(200, json={"total": len(rows), "startIndex": 0, "devices": rows})
        if path == "/rmm/packagecontrol/device/packages/install":
            if self.ota_device_packages_status != 200:
                return httpx.Response(self.ota_device_packages_status, json={"error": "Forbidden"})
            return coat(self.ota_device_packages.get(q.get("agentId"), []))
        if path == "/rmm/packagecontrol/image/packages":
            key = q.get("searchKey", "")
            rows = [p for p in self.ota_image_pkgs if key in p["pkgName"]]
            start, cnt = int(q.get("startIndex", 0)), int(q.get("obtainCnt", 30))
            return httpx.Response(200, json={"e": rows[start:start + cnt], "totalCnt": len(rows), "startIndex": start})
        if path == "/rmm/packagecontrol/package/app/brick":
            kind = q.get("kind", "ALL").upper()
            rows = [r for r in self.store_apps if kind == "ALL" or r.get("kind", "APP") == kind]
            size, no = int(q.get("pageSize", 5)), int(q.get("no", 1))
            return httpx.Response(200, json={"total": len(rows), "e": rows[(no - 1) * size:no * size]})
        if path == "/rmm/packagecontrol/package/installable/brick":
            return coat(self.ota_apps.get(q.get("agentId"), []))
        if path == "/rmm/packagecontrol/package/latest/storageinfo":
            return coat(self.ota_app_storages.get(q.get("groupType"), []))
        mm = re.fullmatch(r"/rmm/packagecontrol/stg/(\d+)/version", path)
        if mm:
            return coat(self.ota_app_versions.get((int(mm.group(1)), q.get("groupType")), []))
        if path == "/rmm/schedulecontrol/somedevice/schedule":
            return coat(self.ota_schedules)
        return None

    # -- App Store publishing ----------------------------------------------
    @staticmethod
    def _multipart(req: httpx.Request) -> dict:
        """{field: str, or (filename, bytes, content type) for file parts}; a non-multipart body fails loudly."""
        import email
        import email.policy

        ctype = req.headers.get("Content-Type", "")
        assert ctype.startswith("multipart/form-data"), f"expected multipart, got {ctype}"
        msg = email.message_from_bytes(f"Content-Type: {ctype}\r\n\r\n".encode() + req.content,
                                       policy=email.policy.HTTP)
        out: dict = {}
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            data = part.get_payload(decode=True) or b""
            fname = part.get_filename()
            out[name] = (fname, data, part.get_content_type()) if fname else data.decode("utf-8")
        return out

    def _validate_pkg(self, name: str, content: bytes) -> str:
        """Like PackageParser.doXmlParse: PackageDescription in the zip comment, sorted Tags matching the name,
        file name = PackageType-v<Version>-<md5>.zip, Deploy.xml present."""
        import hashlib
        import io
        import xml.etree.ElementTree as ET
        import zipfile

        z = zipfile.ZipFile(io.BytesIO(content))
        grp = re.fullmatch(r"(.+)-group-v([\d.]+)-([0-9a-f]{32})\.zip", name)
        if grp:   # PackageGroupFileUnzip: top-level package zips, each parsed on its own
            if grp.group(3) != hashlib.md5(content).hexdigest():
                return "MD5_FAILED"
            members = [n for n in z.namelist() if "/" not in n]
            codes = {self._validate_pkg(n, z.read(n)) for n in members}
            ok = members and codes == {"SUCCESS"} and all(n.startswith(grp.group(1) + "(") for n in members)
            return "SUCCESS" if ok else "PACKAGE_INVALID"
        root = ET.fromstring(z.comment.decode("utf-8"))
        base = root.find("BaseSettings")
        ptype, ver, tags = base.findtext("PackageType"), base.findtext("Version"), base.findtext("Tags")
        if tags != ",".join(sorted(tags.split(","))) or ptype[ptype.index("(") + 1:-1] != tags:
            return "PACKAGE_INVALID"
        if name != f"{ptype}-v{ver}-{hashlib.md5(content).hexdigest()}.zip" or "Deploy.xml" not in z.namelist():
            return "PACKAGE_INVALID"
        return "SUCCESS"

    def _publish(self, req: httpx.Request, m: str, path: str, q: dict) -> httpx.Response | None:
        coat = lambda items: httpx.Response(200, json={"total": len(items), "e": items})  # noqa: E731
        if m == "GET" and path == "/rmm/storagemanager/storages":
            return httpx.Response(200, json={"e": self.pub_storages, "totalCnt": len(self.pub_storages),
                                             "startIndex": 0})
        if m == "GET" and path == "/rmm/otadevicemanager/tagDevice":
            return httpx.Response(200, json={"total": len(self.pub_tags), "tags": self.pub_tags})
        if m == "GET" and path == "/rmm/packagecontrol/cluster/package/category":
            return coat(self.pub_categories)
        if m == "GET" and path == "/rmm/packagecontrol/cluster/package/company":
            return coat(self.pub_companies)
        if m == "GET" and path == "/rmm/packagecontrol/contact":
            return coat(self.pub_contacts)
        if m == "GET" and path == "/rmm/packagecontrol/package/typeValid":
            return httpx.Response(200, json={"pkgType": q["pkgType"], "valid": q["pkgType"] not in self.pub_used_types})
        if m == "POST" and path == "/rmm/packagecontrol/package":
            form = self._multipart(req)
            fname, content, _ = form["files"]
            stg = int(form["stgId"])
            code = self.pub_upload_result or ("INACCESSIBLE_STORAGE" if stg == 1 else "SUCCESS")
            if code == "SUCCESS":
                self.pub_uploads.append({"stgId": stg, "name": fname, "content": content,
                                         "parse": self.pub_parse_error or self._validate_pkg(fname, content)})
            return httpx.Response(200, json=[{"name": fname, "pkgOwnerId": 77, "stgId": stg, "errorCode": code,
                                              "oprtRetMsg": code}])
        if m == "GET" and path == "/rmm/packagecontrol/byname/package/uploadstatus":
            up = next((u for u in self.pub_uploads if u["name"] == q.get("name")), None)
            if up is None or q.get("pkgOwnerId") != "77":
                return coat([])
            self.pub_status_calls += 1
            if up["parse"] != "SUCCESS":
                row = {"status": "PKG_PARSE_END", "errorCode": up["parse"], "errorMessage": up["parse"]}
            else:
                status = ["PKG_PARSE_END", "UPLOADING", "UPLOAD_END"][min(self.pub_status_calls - 1, 2)]
                row = {"status": status, "errorCode": "SUCCESS"}
            return coat([{"pkgName": up["name"], "pkgOwnerId": 77, "totalSize": len(up["content"]),
                          "transferedSize": len(up["content"]), **row}])
        if m == "GET" and path == "/rmm/packagecontrol/bytype/package":
            rows = self.pub_pkgs.get(q.get("type"), [])
            return httpx.Response(200, json={"e": rows, "totalCnt": len(rows), "startIndex": 0})
        if m == "GET" and path == "/rmm/schedulecontrol/schedule/cnt":
            return httpx.Response(200, json={"totalCnt": self.pub_schedules.get(q.get("groupType"), 0)})
        if m == "DELETE" and path in ("/rmm/packagecontrol/bytype/package", "/rmm/packagecontrol/cluster/package"):
            params = {k: req.url.params.get_list(k) for k in req.url.params.keys()}
            self.pub_deletes.append((path, params))
            if not self.pub_delete_ignored:
                if path.endswith("bytype/package"):
                    for gt in params["groupType"]:
                        self.pub_pkgs.pop(gt, None)
                        self.ota_app_storages.pop(gt, None)
                else:
                    for gt, pkgs in self.pub_pkgs.items():
                        gone = {p["pkgVersion"] for p in pkgs if p["pkgName"] in params["names"]}
                        self.pub_pkgs[gt] = [p for p in pkgs if p["pkgName"] not in params["names"]]
                        for key in [k for k in self.ota_app_versions if k[1] == gt]:
                            self.ota_app_versions[key] = [v for v in self.ota_app_versions[key]
                                                          if v["version"] not in gone]
                        if not self.pub_pkgs[gt]:
                            self.ota_app_storages.pop(gt, None)
            return coat([{"name": n, "errorCode": "SUCCESS"} for n in params.get("names", params.get("groupType", []))])
        if m == "GET" and path in ("/rmm/packagecontrol/bytype/package/deletestatus",
                                   "/rmm/packagecontrol/cluster/package/deletestatus"):
            self.pub_delete_status_calls += 1
            status = "DELETE_START" if self.pub_delete_status_calls == 1 else "DELETE_END"
            keys = req.url.params.get_list("names") or req.url.params.get_list("type")
            key = "pkgName" if path.startswith("/rmm/packagecontrol/cluster") else "pkgType"
            return coat([{key: k, "status": status, "errorCode": "SUCCESS", "errorMessage": "Success"} for k in keys])
        if m == "GET" and path == "/rmm/packagecontrol/package/app":
            app = self.pub_apps.get(q.get("groupType"))
            if app is None:
                return httpx.Response(400, json={"error": "Not Found"})
            return httpx.Response(200, json=app)
        if m == "PATCH" and path == "/rmm/packagecontrol/package/detail":
            form = self._multipart(req)
            self.pub_patches.append((q, form))
            if q.get("groupType") not in self.pub_apps or not q.get("stgId"):
                return httpx.Response(400, json={"error": "Invalid argument"})
            return httpx.Response(200, json={"groupType": q["groupType"], "pkgOwnerId": 77, "errorCode": "SUCCESS",
                                             "oprtRetMsg": "Success"})
        if m == "POST" and path == "/rmm/packagecontrol/package/detail":
            form = self._multipart(req)
            self.pub_details.append(form)
            if not form.get("groupType") or "stgId" not in form:
                return httpx.Response(400, json={"error": "Invalid argument"})
            self.pub_used_types.add(form["groupType"])
            return httpx.Response(200, json={"groupType": form["groupType"], "pkgOwnerId": 77, "errorCode": "SUCCESS",
                                             "oprtRetMsg": "Success"})
        return None

    # -- rule engine ------------------------------------------------------
    def add_rule(self, agent_id: str, plugin: str, sensor_id: str, rule: dict) -> int:
        """Like RuleEngineBean.addRuleEngine / syncRuleEngine2Database, including the purge bug."""
        content = json.dumps(rule, sort_keys=True).replace(agent_id, "<agentId>")
        rid = next((i for i, r in self.rule_engines.items() if r["sensorId"] == sensor_id and r["content"] == content), None)
        if rid is None:
            rid = self._next_rule_id
            self._next_rule_id += 1
            self.rule_engines[rid] = {"plugin": plugin, "sensorId": sensor_id, "content": content,
                                      "createTs": self.now, "updateTs": self.now}
        if not any(d["rule_id"] == rid and d["agent_id"] == agent_id for d in self.rule_devices):
            self.rule_devices.append({"rule_id": rid, "agent_id": agent_id, "apply_ts": self.now})
            self.now += 1
        # sqlPurifyRuleEngineDevice: superseded rules of this agent lose ALL their device mappings
        mine = sorted((d for d in self.rule_devices if d["agent_id"] == agent_id),
                      key=lambda d: d["apply_ts"], reverse=True)
        seen, stale = set(), set()
        for d in mine:
            sid = self.rule_engines[d["rule_id"]]["sensorId"]
            if sid in seen:
                stale.add(d["rule_id"])
            else:
                seen.add(sid)
        self.rule_devices = [d for d in self.rule_devices if d["rule_id"] not in stale]
        used = {d["rule_id"] for d in self.rule_devices}
        self.rule_engines = {i: r for i, r in self.rule_engines.items() if i in used}
        return rid

    def _rules(self, m: str, path: str, q: dict, body: dict) -> httpx.Response | None:
        if m == "GET" and path == "/rmm/v1/rule-engines":
            agent = q.get("agentId")
            ids = [d["rule_id"] for d in self.rule_devices if d["agent_id"] == agent] if agent else list(self.rule_engines)
            out = []
            for i in ids:
                r = self.rule_engines[i]
                content = r["content"].replace("<agentId>", agent) if agent else r["content"].replace("<agentId>", "&lt;agentId&gt;")
                out.append({"ruleId": i, "plugin": r["plugin"], "sensorId": r["sensorId"], "rule": json.loads(content),
                            "createTs": r["createTs"], "updateTs": r["updateTs"]})
            return httpx.Response(200, json={"rules": out})
        if m == "POST" and path == "/rmm/v1/rule-engines":
            assert body["agentId"] and body["plugin"] and body["sensorId"] and isinstance(body["rule"], dict), body
            assert body["sensorId"].startswith(body["plugin"] + "/"), body
            self.rule_calls.append(("POST", body))
            self.add_rule(body["agentId"], body["plugin"], body["sensorId"], body["rule"])
            return httpx.Response(200, json={"result": True})
        if m == "DELETE" and path.startswith("/rmm/v1/rule-engines/"):
            rid = int(path.rsplit("/", 1)[1])
            self.rule_calls.append(("DELETE", {"rule_id": rid, **q}))
            if rid not in self.rule_engines:
                return httpx.Response(404, json={"errorCode": 1})
            agent = q.get("agentId")
            self.rule_devices = [d for d in self.rule_devices
                                 if not (d["rule_id"] == rid and (agent is None or d["agent_id"] == agent))]
            used = {d["rule_id"] for d in self.rule_devices}
            self.rule_engines = {i: r for i, r in self.rule_engines.items() if i in used}
            return httpx.Response(200, json={"result": True})
        if m in ("PUT", "PATCH") and path.startswith("/rmm/v1/rule-engines"):
            raise AssertionError(f"{m} {path} changes a shared rule for many devices; the MCP server must not call it")
        return None

    def _modbus_pm(self) -> dict:
        def group(name, asm, keys):
            return {"bn": name, **({"basm": asm} if asm else {}),
                    "e": [_e(k.rsplit("/", 1)[1], self.modbus[k]) for k in keys]}
        return {
            "handler": "Modbus_Handler",
            "Coils": group("Coils", "rw", ["/Coils/LED0"]),
            "Discrete Inputs": group("Discrete Inputs", "r", ["/Discrete Inputs/Input0"]),
            "Holding Registers": {"bn": "Holding Registers", "e": [
                {**_e("Data0", self.modbus["/Holding Registers/Data0"]), "asm": "rw"}]},
        }

    def _device(self) -> dict:
        plugins = ("ProcessMonitor", "SUSIControl", "terminal", "power_onoff", "screenshot", "remote_kvm",
                   "protection", "recovery", "Syslog", "Modbus_Handler", "RuleEngine", "HDDMonitor", "NetMonitor")
        return {
            "did": DID, "name": "Line-B-AOI-03", "agentId": AGENT_ID, "connected": self.is_connected(),
            "ostype": self.ostype, "localip": "10.0.0.31", "cpuname": "Intel Core i5", "mac": "000BAB578433",
            "wolmode": self.wolmode, "wolrepeater": self.wolrepeater, "login_unix_ts": 1_795_000_000_000,
            "devicegroups": [{"gid": 1, "name": "Line-B"}],
            "functionList": "wol,shutdown,restart,hibernate",
            "lock": self.lock, "version": self.agent_version, "tag": "WISEAgent,x86,Windows",
            "upgrade": self.ota_agent_update, "upgradeapp": False,
            # Like the real API, an offline device reports no plugins (DS054, 2026-11-20).
            "plugins": [{"plugin": p, "normal": True} for p in plugins] if self.is_connected() else [],
        }

    def is_connected(self) -> bool:
        if not self.connected and self.online_at is not None and self.now >= self.online_at:
            self.connected = True
        return self.connected

    def _relay(self) -> dict:
        return {
            "did": RELAY_DID, "name": "Line-B-HMI-01", "agentId": RELAY_AGENT_ID, "connected": self.relay_connected,
            "ostype": "Windows 10 Enterprise", "localip": "10.0.1.20", "mac": "000BAB0000AA", "wolmode": 0,
            "wolrepeater": "", "login_unix_ts": 1_795_100_000_000, "devicegroups": [{"gid": 1, "name": "Line-B"}],
            "plugins": [{"plugin": p, "normal": True} for p in ("terminal", "power_onoff", "ProcessMonitor")],
        }

    def _devices(self, q: dict) -> httpx.Response:
        devs = []
        for d in (self._device(), self._relay()):
            # the list API names the agent id field 'agentid' (lowercase) and adds wolrepeatername
            entry = {k: v for k, v in d.items() if k != "agentId"}
            entry["agentid"] = d["agentId"]
            if d["did"] == DID and self.wolmode == 2:
                entry["wolrepeatername"] = self._relay()["name"] if self.wolrepeater == RELAY_AGENT_ID else ""
            # only the list API carries upgradeimg (DeviceGroupMgmt.getDeviceUpgradeImageData)
            entry["upgradeimg"] = self.ota_image if d["did"] == DID else None
            devs.append(entry)
        like, field = q.get("like"), q.get("likeField", "name")
        if like:
            key = "agentid" if field == "agentId" else field
            devs = [d for d in devs if like.lower() in str(d.get(key, "")).lower()]
        if "connected" in q:
            devs = [d for d in devs if d["connected"] == (q["connected"] == "true")]
        if q.get("orderBy"):
            key = {"logints": "login_unix_ts"}.get(q["orderBy"], q["orderBy"])
            devs.sort(key=lambda d: d.get(key) or 0, reverse=q.get("orderType", "asc").lower() == "desc")
        return httpx.Response(200, json={"total": len(devs), "devices": devs})

    def _histdata(self, q: dict) -> httpx.Response:
        fmt = "%Y-%m-%d %H:%M:%S.%f"
        begin = int(datetime.strptime(q["beginTs"], fmt).replace(tzinfo=timezone.utc).timestamp() * 1000)
        end = int(datetime.strptime(q["endTs"], fmt).replace(tzinfo=timezone.utc).timestamp() * 1000)
        assert q["agentId"] == AGENT_ID and q["plugin"] == "ProcessMonitor"
        items = []
        t = begin - begin % STEP_MS + STEP_MS
        while t <= end:
            v = self.mem_usage_pct(t) if q["sensorId"].endswith("usagePhysMem") else self.system_cpu(t)
            if self.scenario_pressure_until is not None:
                if t > self.scenario_pressure_until:
                    break   # the device was off after this point
                if q["sensorId"].endswith("usagePhysMem"):
                    frac = (t - (self.scenario_pressure_until - 3_600_000)) / 3_600_000
                    v = 40 + 52 * min(1.0, max(0.0, frac))
            items.append({"sensorId": q["sensorId"], "v": v, "ts": t, "opTS": t - 3})
            t += STEP_MS
        # Like DataMgmt: sort by `order` (desc unless "asc"), then keep the first `amount`.
        if q.get("order", "").lower() != "asc":
            items.reverse()
        items = items[: min(int(q.get("amount", 10_000)), 10_000)]
        # Mimic DataMgmt's cache path which nests the array: itemList = [[...]]
        return httpx.Response(200, json={"connected": True, "total": 1, "itemList": [items]})

    def _intermittent(self, body: dict) -> httpx.Response:
        if self.fail_intermittent:
            return httpx.Response(403, json={"errorCode": 1104, "description": "permission denied"})
        # DeviceCtrl rejects non-integer interval/timeout
        assert isinstance(body["interval"], int) and isinstance(body["timeout"], int), body
        assert body["agentid"] == AGENT_ID and body["plugin"] in ("ProcessMonitor", "NetMonitor"), body
        if not self.connected:
            return httpx.Response(400, json={"errorCode": 1, "description": "device offline"})
        self.intermittent_calls.append(body)
        if body["plugin"] == "NetMonitor":
            self.net_live_interval_ms = body["interval"] * 1000
            self.net_live_until = self.now + body["timeout"] * 1000
        elif not self.agent_ignores_live:
            self.live_interval_ms = body["interval"] * 1000
            self.live_until = self.now + body["timeout"] * 1000
        return httpx.Response(200, json={"result": True})

    def _latest(self, q: dict) -> httpx.Response:
        plugin = q["plugin"]
        if q.get("sensorId"):
            # DataMgmt with sensorId answers a flat itemList (verified on DESKTOP-MT3CC6E, 2026-11-25)
            full = json.loads(self._latest({k: v for k, v in q.items() if k != "sensorId"}).content)
            flat = flatten_sensors(_arrays_as_groups(full.get(plugin) or {}))
            if q["sensorId"] in flat:
                val = flat[q["sensorId"]]
                key = "bv" if isinstance(val, bool) else ("sv" if isinstance(val, str) else "v")
                items = [{"agentId": AGENT_ID, key: val, "n": q["sensorId"].rsplit("/", 1)[-1],
                          "sensorId": q["sensorId"], "ts": self.now}]
            else:
                # Real DeviceOn: an unknown sensorId answers the plugin's whole payload (2026-11-25)
                items = [full[plugin]] if plugin in full else []
            return httpx.Response(200, json={"connected": self.is_connected(), "itemList": items})
        if plugin == "ProcessMonitor":
            if q.get("source") == "autoreport":
                body = self._periodic_pm()
            else:
                body = self._live_pm()
        elif plugin == "Modbus_Handler":
            body = self._modbus_pm()
        elif plugin == "NetMonitor":
            body = self._net(autoreport=q.get("source") == "autoreport")
            if body is None:
                return httpx.Response(404, json={"errorCode": 1})
        elif plugin == "HDDMonitor":
            body = {"handler": "HDDMonitor", "ts": self.now,
                    "hddInfoList": [{"bn": "Disk0", "e": [_e("health", self.drive_health), _e("hddTemp", 32)]},
                                    {"bn": "Disk1", "e": [_e("health", 100), _e("hddTemp", 0)]}],
                    "DiskInfo": [{"bn": bn, "e": [_e("Total Disk Space", t), _e("Free Disk Space", f)]}
                                 for bn, (t, f) in self.disks.items()]}
        elif plugin == "SUSIControl":
            body = {"handler": "SUSIControl", "Hardware Monitor": {"bn": "Hardware Monitor", "Temperature": {
                "bn": "Temperature", "e": [_e("CPU", 78.0 if self.in_peak(self.now) else 48.0), _e("SYS", 40.0)]}}}
        else:
            return httpx.Response(404, json={"errorCode": 1})
        return httpx.Response(200, json={"connected": True, plugin: body})

    # -- ProcessMonitor payloads -----------------------------------------
    def mem_usage_pct(self, t_ms: int) -> float:
        return self.mem_used_mb(t_ms) / 16384 * 100

    def _system_info(self, t_ms: int) -> dict:
        if self.scenario == "memory":  # 16 GB box
            total_kb = 16384 * 1024
            avail_kb = total_kb - self.mem_used_mb(t_ms) * 1024
            return {"bn": "System Monitor Info",
                    "e": [_e("CPU Usage", self.system_cpu(t_ms)), _e("totalPhysMemKB", total_kb),
                          _e("availPhysMemKB", avail_kb), _e("usagePhysMem", self.mem_usage_pct(t_ms))]}
        return {"bn": "System Monitor Info",
                "e": [_e("CPU Usage", self.system_cpu(t_ms)), _e("totalPhysMemKB", 8_000_000),
                      _e("availPhysMemKB", 2_000_000), _e("usagePhysMem", 75)]}

    def _periodic_pm(self) -> dict:
        ts = self.now - self.now % PERIODIC_MS
        return {"handler": "ProcessMonitor", "agentId": AGENT_ID, "dataFlow": 1, "seq": 1,
                "System Monitor Info": self._system_info(ts), "ts": ts, "opTS": ts}

    def _full_pm(self, ts: int, stress_cpu: float | None = None) -> dict:
        peak = self.in_peak(ts)

        def proc(pid, name, owner, cpu, mem=10_000):
            return {"bn": f"{pid}-{name}", "e": [_e("Name", name), _e("PID", pid), _e("Owner", owner),
                                                  _e("CPU Usage", cpu), _e("Mem Usage", mem), _e("IsActive", True)]}

        procs = [proc(100, "cagent", "root", 1), proc(1, "systemd", "root", 0),
                 proc(200, "chrome", "op", 3), proc(300, "chrome", "op", 2)]
        if self.scenario == "memory":
            procs.append(proc(400, "explorer.exe", "op", 1, mem=256_000))
            lk = self.leak(ts)
            if lk and not self.hide_leak and lk[0] not in self.killed:
                procs.append(proc(lk[0], LEAK_NAME, "op", 0, mem=lk[1] * 1024))
        elif self.alive():
            cpu = stress_cpu if stress_cpu is not None else (85 if peak else 0.3)
            procs.append(proc(self.stress_pid, self.stress_name, "op", cpu))
        return {"handler": "ProcessMonitor", "agentId": AGENT_ID,
                "Process Monitor Info": procs, "System Monitor Info": self._system_info(ts), "ts": ts, "opTS": ts}

    # -- NetMonitor payloads ----------------------------------------------
    def _net(self, autoreport: bool) -> dict | None:
        if autoreport:
            ts = self.now - self.now % 60_000
        elif self.now < self.net_live_until:
            ts = self.now - self.now % self.net_live_interval_ms
        elif self.net_live_until:
            ts = self.net_live_until - self.net_live_until % self.net_live_interval_ms
        elif self.net_has_full_data:
            ts = self.start - 24 * 3600_000
        else:
            return None
        sample_t = ts - ts % 6000      # the agent refreshes its values every ~6 s
        recv = self.net_recv_mbps(sample_t)
        adapters = [
            # bn, name, description, status, link Mbps, send %, recv %, send B/s, recv B/s
            ("Index2@2DEthernet 2", "Ethernet 2", "Intel(R) Ethernet Controller X550", "Connected", 1000,
             2.0, recv / 1000 * 100, 250_000, 0),                     # Windows: recvDataInterval stays 0
            ("Index1@2D乙太網路", "乙太網路", "Intel(R) Ethernet Connection I219-LM",
             "Connected", 100, 0.5, 1.0, 62_500, 0),                  # localized name (wun-NB141205)
            ("Index13@2Dbr-9a7b92161973", "br-9a7b92161973", "", "Connected", 10000,
             0.0, 0.0, 0, 0),                                          # idle docker bridge (Ubuntu)
            ("Index3@2DvEthernet (WSL)", "vEthernet (WSL)", "Hyper-V Virtual Ethernet Adapter", "Connected", 4294,
             0.0, 0.0, 1000, 0),                                       # link speed overflow
            ("Index5@2DWi-Fi", "Wi-Fi", "Intel(R) Wi-Fi 6E AX210", "Disconnect", 0, 0.0, 0.0, 0, 0),
        ]
        items = []
        for bn, name, desc, status, link, s_pct, r_pct, s_b, r_b in adapters:
            if autoreport:
                items.append({"bn": bn, "e": [_e("netUsage", s_pct + r_pct)]})
            else:
                items.append({"bn": bn, "e": [
                    _e("adapterName", name), _e("adapterDescription", desc), _e("type", "Ethernet"),
                    _e("netStatus", status), _e("Link SpeedMbps", link), _e("netUsage", s_pct + r_pct),
                    _e("sendDataInterval", s_b), _e("sendThroughput", s_pct),
                    _e("recvDataInterval", r_b), _e("recvThroughput", r_pct)]})
        if autoreport:
            items += items[:2]    # Ubuntu's auto-report repeats adapters
        return {"handler": "NetMonitor", "ts": ts, "netMonInfoList": items}

    def _live_pm(self) -> dict:
        if self.now < self.live_until:
            return self._full_pm(self.now - self.now % self.live_interval_ms)
        if self.live_until:  # last upload of a finished intermittent report stays in the table
            end = self.live_until - self.live_until % self.live_interval_ms
            return self._full_pm(end)
        # stale leftover from someone's portal session 3 hours ago
        return self._full_pm(self.start - 3 * 3600_000, stress_cpu=0)


class FakeTerminal:
    """Test double for terminal.TerminalClient that understands the scripts remote_exec builds.

    It decodes -EncodedCommand, recognises the stage / wait / event-log / system-wrapper
    scripts, and answers like the real agent would (base64 payload after __DOMCP_B64__).
    """

    B64 = "__DOMCP_B64__"

    def __init__(self, fake: FakeDeviceOn):
        self.fake = fake
        self.calls: list[str] = []          # decoded scripts / raw command lines
        self.staged: dict[str, str] = {}    # run_id -> .ps1 content
        self.system_output = "DESKTOP-TEST\r\n中文"
        self.user_output = "user=desktop-test\\op session=1"
        self.events: list[dict] = [{"time": "2026-11-18T16:00:00+08:00", "level": "Error", "id": 7031,
                                    "source": "Service Control Manager", "message": "The X service terminated."}]
        self.eventlog_error: str | None = None
        self.fail = False
        self.agents: list[str] = []
        # find_wol_relay_candidates: the relay's own IPv4 config (Get-NetIPAddress) and ARP hit
        self.relay_addrs = [{"ip": "10.0.1.20", "prefix": 23, "nic": "Ethernet"}]
        self.relay_neighbor = ["10.0.0.31"]
        # $r of analyze_last_shutdown / find_process_autostart / request_disable_autostart probes
        self.shutdown_probe: dict = {}
        self.autostart_result: dict = {}
        self.task_state: dict = {"exists": False}
        self.disabled: list[str] = []
        # Linux terminal: (user, password) the device's /bin/login accepts; None = opens a shell directly
        self.linux_login: tuple[str, str] | None = None
        self.logins_tried: list[str] = []     # user names typed at login:
        self.login_probes = 0                 # needs_login() calls

    @classmethod
    def _emit(cls, text: str) -> str:
        return cls.B64 + base64.b64encode(text.encode("utf-8")).decode()

    async def needs_login(self, agent_id):
        from deviceon_mcp.terminal import TerminalError
        if self.fail:
            raise TerminalError("terminal connection failed: refused")
        self.login_probes += 1
        return self.linux_login is not None

    async def run(self, agent_id, cmdline, timeout_sec=60, windows=True, login=None):
        from deviceon_mcp.terminal import LoginRequired, TerminalError, TerminalResult
        if self.fail:
            raise TerminalError("terminal connection failed: refused")
        assert agent_id in (AGENT_ID, RELAY_AGENT_ID)
        assert windows or login is None or "***" in repr(login), "LinuxLogin must not print the password"
        if not windows and self.linux_login is not None:
            if login is None:
                raise LoginRequired("the device's Linux terminal asks for an OS login")
            self.logins_tried.append(login.user)
            if (login.user, login.password) != self.linux_login:
                raise LoginRequired(f"the device refused the OS login for user {login.user!r}", rejected=True)
        self.agents.append(agent_id)
        assert len(cmdline) <= 7_500, "websocket message would exceed the server's ~8 KB limit"
        script = cmdline
        if "-EncodedCommand " in cmdline:
            script = base64.b64decode(cmdline.split("-EncodedCommand ", 1)[1]).decode("utf-16-le")
        self.calls.append(script)
        if "#DOMCP:" in script:
            tag = script.split("#DOMCP:", 1)[1].split("\n", 1)[0].strip()
            if tag == "subnet":
                assert agent_id == RELAY_AGENT_ID
                payload = {"addrs": self.relay_addrs[0] if len(self.relay_addrs) == 1 else self.relay_addrs,
                           "neighbor": self.relay_neighbor}
            elif tag == "shutdown":
                payload = self.shutdown_probe
            elif tag == "autostart":
                payload = self.autostart_result
            elif tag == "autostart-state":
                payload = self.task_state
            elif tag == "autostart-disable":
                self.disabled.append(script)
                payload = {"state": "Disabled", "still_running_pids": []}
            else:
                raise AssertionError(f"unknown probe {tag}")
            return TerminalResult(self._emit(json.dumps(payload)), True, 0.5)
        if "'staged'" in script:
            b64 = script.split("FromBase64String('", 1)[1].split("'", 1)[0]
            run_id = re.search(r"DeviceOnMCP\\(\w+)\.ps1", script).group(1)
            self.staged[run_id] = base64.b64decode(b64).decode("utf-8")
            out = "staged"
        elif "DEVICEON-MCP " in script and "Get-WinEvent" in script and "ProviderName='WSH'" in script:
            run_id = script.split("DEVICEON-MCP ", 1)[1].split("'", 1)[0]
            launched = any(run_id in l["arg"] for l in self.fake.launches)
            out = self._emit(self.user_output) if launched and self.fake.launch_result else "__DOMCP_NO_EVENT__"
        elif "Get-WinEvent -FilterHashtable $f" in script:
            if self.eventlog_error:
                out = self._emit("DOMCP_ERROR " + self.eventlog_error)
            else:
                events = self.events[0] if len(self.events) == 1 else self.events  # PS unwraps 1-element arrays
                out = self._emit(json.dumps({"matched": len(self.events), "scanned_cap": 2000, "events": events}))
        elif script.startswith("$ProgressPreference") and "$o = try" in script:
            out = self._emit(self.system_output)
        else:  # plain cmd line (cmd shell, del ...)
            out = self.system_output if not cmdline.startswith("del ") else ""
        return TerminalResult(out, True, 0.5)
