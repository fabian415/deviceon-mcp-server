"""Thin async client for the DeviceOn Portal REST API (/rmm/v1/...).

Only the endpoints the PoC needs are wrapped. Request/response shapes follow the
apidoc comments in WebApp (DeviceAPIDoc, DataAPIDoc, ProcessCtrlAPIDOC).
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
from typing import Any

import httpx

from .config import Settings

# DataMgmt parses beginTs/endTs with "yyyy-MM-dd HH:mm:ss.SSS" in UTC.
_TS_FORMAT = "%Y-%m-%d %H:%M:%S"


class DeviceOnError(Exception):
    def __init__(self, status: int, message: str, body: Any = None):
        super().__init__(f"DeviceOn API error {status}: {message}")
        self.status = status
        self.body = body


def format_ts(dt: datetime) -> str:
    dt = dt.astimezone(timezone.utc)
    return dt.strftime(_TS_FORMAT) + f".{dt.microsecond // 1000:03d}"


class DeviceOnClient:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        headers = {"Accept": "application/json"}
        if settings.token:
            headers["Authorization"] = f"Bearer {settings.token}"
        else:
            raw = f"{settings.username}:{settings.password}".encode("utf-8")
            headers["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
        self._verify = settings.verify_tls
        self._http = httpx.AsyncClient(
            base_url=settings.base_url,
            headers=headers,
            verify=settings.verify_tls,
            timeout=settings.timeout_sec,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            resp = await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as ex:
            raise DeviceOnError(0, f"{method} {path} failed: {ex}") from ex
        if resp.status_code >= 400:
            try:
                body = resp.json()
            except ValueError:
                body = resp.text
            raise DeviceOnError(resp.status_code, f"{method} {path}", body)
        if not resp.content:
            return None
        return resp.json()

    # ---- devices -------------------------------------------------------

    async def list_devices(
        self,
        like: str | None = None,
        like_field: str = "name",
        connected: bool | None = None,
        page_size: int = 20,
        page_no: int = 1,
        order_by: str | None = None,
        order_type: str = "asc",
    ) -> dict:
        """GET /v1/devicegroups/devices (DeviceGroupMgmt, 'Get Devices/AllGroup').

        order_by is a deviceview column (name, connected, logints, createts, ...)."""
        params: dict[str, Any] = {"pageSize": page_size, "no": page_no}
        if order_by:
            params["orderBy"] = order_by
            params["orderType"] = order_type
        if like:
            params["like"] = like
            params["likeField"] = like_field
        if connected is not None:
            params["connected"] = str(connected).lower()
        return await self._request("GET", "/v1/devicegroups/devices", params=params)

    async def get_device(self, did: int) -> dict:
        """GET /v1/devices/{did}; returns the single device object."""
        data = await self._request("GET", f"/v1/devices/{did}")
        devices = (data or {}).get("devices") or []
        if not devices:
            raise DeviceOnError(404, f"device {did} not found")
        return devices[0]

    # ---- data ----------------------------------------------------------

    async def get_hist_data(
        self,
        did: int,
        agent_id: str,
        plugin: str,
        sensor_id: str,
        begin: datetime,
        end: datetime,
        amount: int = 10000,
        order: str = "asc",
    ) -> list[dict]:
        """GET /v1/data/devices/{did}/histdata -> list of {sensorId, v, ts, opTS}."""
        params = {
            "agentId": agent_id,
            "plugin": plugin,
            "sensorId": sensor_id,
            "beginTs": format_ts(begin),
            "endTs": format_ts(end),
            "amount": amount,
            "order": order,
        }
        data = await self._request("GET", f"/v1/data/devices/{did}/histdata", params=params)
        items = (data or {}).get("itemList") or []
        # When DataMgmt serves from its cache it wraps the cached array once more
        # (resultAry.put(cacheData)), so itemList may arrive as [[...]]. Flatten it.
        flat: list[dict] = []
        for item in items:
            if isinstance(item, list):
                flat.extend(i for i in item if isinstance(i, dict))
            elif isinstance(item, dict):
                flat.append(item)
        return flat

    async def get_latest_data(
        self,
        did: int,
        agent_id: str,
        plugin: str,
        sensor_id: str | None = None,
        source: str | None = None,
    ) -> dict:
        """GET /v1/data/devices/{did}/latestdata -> {"connected": bool, "<plugin>": {...}}.

        Without sensorId DataMgmt reads plugin_live_data first (written by
        intermittent reports, commCmd 534) and falls back to plugin_latest_raw_data
        (periodic auto-report). source="autoreport" reads only the periodic data.
        """
        params = {"agentId": agent_id, "plugin": plugin}
        if sensor_id:
            params["sensorId"] = sensor_id
        if source:
            params["source"] = source
        return await self._request("GET", f"/v1/data/devices/{did}/latestdata", params=params) or {}

    async def start_intermittent_report(
        self, agent_id: str, plugin: str, interval_sec: int, timeout_sec: int
    ) -> dict:
        """PUT /v1/devicectrl/intermittent_report -> {"result": true}.

        Asks the agent to upload the plugin's FULL data every interval_sec for
        timeout_sec (DeviceCtrl sends commCmd 533 with autoUploadIntervalMs =
        interval*1000). Both values must be JSON integers, in seconds.
        Requires the GetSensor permission and a connected device.
        """
        body = {"agentid": agent_id, "plugin": plugin, "interval": int(interval_sec), "timeout": int(timeout_sec)}
        return await self._request("PUT", "/v1/devicectrl/intermittent_report", json=body) or {}

    # ---- processes -----------------------------------------------------

    async def get_process_snapshot(self, did: int, agent_id: str) -> dict:
        """Latest ProcessMonitor data, preferring the intermittent-report (live) copy.

        Deliberately NOT GET /v1/processes/devices/{did}: that endpoint reads only the
        periodic auto-report row (which usually lacks the process list) and is cached
        server-side for a whole report interval.
        """
        data = await self.get_latest_data(did, agent_id, "ProcessMonitor")
        return (data or {}).get("ProcessMonitor") or {}

    async def kill_processes(self, did: int, pids: list[int]) -> dict:
        """PUT /v1/processes {"did", "action": "kill", "pids": [...]} -> {"result": bool}."""
        body = {"did": did, "action": "kill", "pids": pids}
        return await self._request("PUT", "/v1/processes", json=body) or {}

    async def launch_process(self, agent_id: str, cmd: str, arg: str, hidden: bool) -> dict:
        """POST /v1/processes (ProcessCtrl.runProcess, commCmd 171) -> {"result": bool}.

        Runs an executable on the device in the logged-on user's session. No output comes
        back; result=false also covers agent-side failures such as arg longer than ~260 chars.
        """
        body = {"agentId": agent_id, "cmd": cmd, "arg": arg, "hidden": hidden}
        return await self._request("POST", "/v1/processes", json=body) or {}

    # ---- power ---------------------------------------------------------

    async def get_power(self, did: int) -> dict:
        """GET /v1/power/devices/{did} -> {"agentId", "functionList": "wol,shutdown,restart", "did"}."""
        data = await self._request("GET", f"/v1/power/devices/{did}")
        return ((data or {}).get("devices") or [{}])[0]

    async def power_device(self, did: int, action: str) -> dict:
        """PUT /v1/power/device {"did", "action": sleep|hibernate|shutdown|restart|start}."""
        return await self._request("PUT", "/v1/power/device", json={"did": did, "action": action}) or {}

    async def set_wol(self, did: int, wolmode: int, wolrepeater: str) -> dict:
        """PATCH /v1/devices/wol (DeviceMgmt.editWOL, needs EditDevice) -> {"result": bool}.

        wolmode 0 = not set (wolrepeater ""), 1 = direct: the server broadcasts (""),
        2 = agent: another online agent on the device's LAN sends it (wolrepeater = its agentId),
        3 = repeater: the server sends to an IP that forwards it (wolrepeater = IPv4).
        """
        body = {"devices": [{"did": did, "wolmode": wolmode, "wolrepeater": wolrepeater}]}
        return await self._request("PATCH", "/v1/devices/wol", json=body) or {}

    # ---- screenshot ----------------------------------------------------

    async def get_screenshot(self, did: int) -> dict:
        """GET /v1/screenshot/devices/{did}?resType=base64 -> {"picBase64": str, "login": bool|None}."""
        data = await self._request("GET", f"/v1/screenshot/devices/{did}", params={"resType": "base64"})
        return (data or {}).get("result") or {}

    # ---- set data ------------------------------------------------------

    async def set_data(self, agent_id: str, plugin: str, entries: list[dict]) -> dict:
        """PUT /v1/devicectrl/data; entries are SenML items like {"n": "/Coils/LED0", "bv": true}.

        Returns {"items": [{"sensorPath", "statusCode", "sv", "ts"}]}.
        """
        body = {"agentId": agent_id, "plugin": plugin, "sensorIds": entries}
        return await self._request("PUT", "/v1/devicectrl/data", json=body) or {}

    # ---- KVM -----------------------------------------------------------

    async def start_kvm(self, agent_id: str, mode: int, repeater_id: int | None, force_restart_vnc: bool) -> dict:
        """POST /v1/kvm (KVMMgmt; keys matched case-insensitively) -> {"KVMmode", "port", "IP"}.

        mode 1 = P2P, 3 = repeater (needs repeaterid).
        """
        body: dict[str, Any] = {"agentid": agent_id, "mode": mode, "forceRestartWinVNC": 1 if force_restart_vnc else 0}
        if repeater_id is not None:
            body["repeaterid"] = repeater_id
        return await self._request("POST", "/v1/kvm", json=body) or {}

    # ---- protection / recovery ----------------------------------------

    async def get_protection(self, did: int) -> dict:
        """GET /v1/protection/devices/{did} -> device dict with installed/activated/expired/functionList."""
        data = await self._request("GET", f"/v1/protection/devices/{did}")
        return ((data or {}).get("devices") or [{}])[0]

    async def protection_device(self, did: int, action: str) -> dict:
        """PUT /v1/protection/device {"did", "action": install|update|protect|unprotect|activate}."""
        return await self._request("PUT", "/v1/protection/device", json={"did": did, "action": action}) or {}

    async def get_recovery(self, did: int) -> dict:
        """GET /v1/recovery/devices/{did} -> device dict with installed/activated/asz/functionList."""
        data = await self._request("GET", f"/v1/recovery/devices/{did}")
        return ((data or {}).get("devices") or [{}])[0]

    async def recovery_device(self, did: int, action: str, remote: bool | None = None, asz: int | None = None) -> dict:
        """PUT /v1/recovery/device {"did", "action": install|update|backup|recovery|activate, "remote"?, "asz"?}."""
        body: dict[str, Any] = {"did": did, "action": action}
        if remote is not None:
            body["remote"] = remote
        if asz is not None:
            body["asz"] = asz  # RecoveryMgmt reads it with getLong
        return await self._request("PUT", "/v1/recovery/device", json=body) or {}

    async def has_remote_backup(self, agent_id: str) -> bool:
        """GET /v1/recovery/devices/remote/backup/{agentId} -> {"result": bool}."""
        data = await self._request("GET", f"/v1/recovery/devices/remote/backup/{agent_id}")
        return bool((data or {}).get("result"))

    # ---- rule engine (threshold alerts, RuleEngineMgmt) -----------------

    async def list_rule_engines(self, agent_id: str) -> list[dict]:
        """GET /v1/rule-engines?agentId= -> rules in effect on that device (needs GetThreshold).

        Each item: {"ruleId", "plugin", "sensorId": "<plugin>/<path>", "rule": {...}, "createTs", "updateTs"}.
        """
        data = await self._request("GET", "/v1/rule-engines", params={"agentId": agent_id})
        return [r for r in (data or {}).get("rules") or [] if isinstance(r, dict)]

    async def add_rule_engine(self, agent_id: str, plugin: str, sensor_id: str, rule: dict) -> dict:
        """POST /v1/rule-engines (needs AddThreshold) -> {"result": true}.

        Device-scoped: the newest rule per sensor wins on that device, so this also replaces the
        device's previous rule for the same sensor. Identical rule content is shared, not duplicated.
        """
        body = {"agentId": agent_id, "plugin": plugin, "sensorId": sensor_id, "rule": rule}
        return await self._request("POST", "/v1/rule-engines", json=body) or {}

    async def delete_rule_engine(self, rule_id: int, agent_id: str) -> dict:
        """DELETE /v1/rule-engines/{id}?agentId= (needs DeleteThreshold): removes the rule from that device only.

        Without agentId the rule would be deleted from every device; this client never does that.
        """
        return await self._request("DELETE", f"/v1/rule-engines/{rule_id}", params={"agentId": agent_id}) or {}

    # ---- DeviceOn events ------------------------------------------------

    async def list_events(
        self, agent_id: str, begin: datetime, end: datetime, amount: int,
        severity: str | None = None, category: str | None = None, contains: str | None = None,
    ) -> dict:
        """GET /v1/events/devices -> {"total", "events": [{unix_ts, severity, category, subtype, message, extMsg, ...}]}.

        EventMgmt.getDeviceEvents: beginTs AND endTs are required (UTC 'yyyy-MM-dd HH:mm:ss.SSS'),
        severity is an exact match (ERROR / WARNING / INFORMATION), category takes CategoryType
        labels ('THRESHOLD|POWER'), like_condition is a case-insensitive regex on like_field.
        """
        params: dict[str, Any] = {
            "agentId": agent_id, "amount": amount, "orderBy": "ts", "orderType": "DESC",
            "beginTs": format_ts(begin), "endTs": format_ts(end),
        }
        if severity:
            params["severity"] = severity
        if category:
            params["category"] = category
        if contains:
            params["like_field"] = "message"
            params["like_condition"] = contains
        return await self._request("GET", "/v1/events/devices", params=params) or {}

    # ---- OTA (WebApp com.rest.ota; paths have no /v1) --------------------
    #
    # Status endpoints poll their table until it returns something, sleeping 100 ms up to the
    # "Timeout" header (default 1000 ms) when the answer is empty. "Timeout: 0" = one query.
    # List answers are wrapped by OTARestfulBase.setCoat as {"total": n, "e": [...]}.

    _OTA_HEADERS = {"Timeout": "0"}

    @staticmethod
    def _coat(data: Any) -> list[dict]:
        items = data.get("e") if isinstance(data, dict) else data
        return [i for i in items or [] if isinstance(i, dict)]

    async def ota_install_status(self, agent_id: str) -> list[dict]:
        """GET /upgradecontrol/bydevice/install/status: downloads/deploys/uninstalls in progress on one device.

        Items are UpgradeStatusInfo: {devID, pkgName, pkgType, version?, statusCode, errorCode, msg,
        percent, action, retryCnt, ts, title?}. statusCode is an EStatusCode name (DOWNLOADING, ...).
        """
        data = await self._request("GET", "/upgradecontrol/bydevice/install/status",
                                   params={"agentId": agent_id}, headers=self._OTA_HEADERS)
        return self._coat(data)

    async def ota_last_failed(self, agent_id: str) -> list[dict]:
        """GET /upgradecontrol/bydevice/lastfailed/upgradestatus?statusType=LFS: latest failed status per package type.

        Backend bug (InformationsFromDB.fromDeviceUpgradeStatus): the stored numeric error code is
        turned back into a name with EErrorCode.values()[code], i.e. by ordinal. Names are right only
        below 40; agent-side codes (SUEC 2001+, image 3000+, CURL 200001+) make the call fail with 500.
        """
        data = await self._request("GET", "/upgradecontrol/bydevice/lastfailed/upgradestatus",
                                   params={"agentId": agent_id, "statusType": "LFS"}, headers=self._OTA_HEADERS)
        return self._coat(data)

    async def ota_device_summary(self, agent_id: str, begin: datetime, end: datetime,
                                 page_no: int = 1, obtain_cnt: int = 30) -> dict:
        """GET /upgradecontrol/bydevice/summary: OTA jobs that included this device, newest first.

        -> {"total": n, "e": [OtaDeviceInfo]} with sessionId, otaTs (epoch ms), otaAct, devId,
        pkgName, pkgGroup, pkgVer, errorCode (EErrorCode name, derived from the job's events:
        SUCCESS / DOWNLOAD_FAILED / DEPLOY_FAILED / UNINSTALL_FAILED / WAIT_RESULT / pre-check code),
        errorMsg (event messages with #TK# translation markers), otaDuration (ms, -1 = n/a).
        """
        params = {"agentId": agent_id, "beginTs": format_ts(begin), "endTs": format_ts(end),
                  "no": page_no, "obtainCnt": obtain_cnt}
        return await self._request("GET", "/upgradecontrol/bydevice/summary", params=params) or {}

    async def ota_batch_detail(self, session_id: int, success: bool, page_no: int = 1, obtain_cnt: int = 30) -> dict:
        """GET /upgradecontrol/summary/detail: per-device results of one OTA job (success or failed ones)."""
        params = {"session": session_id, "success": str(success).lower(), "no": page_no, "obtainCnt": obtain_cnt}
        return await self._request("GET", "/upgradecontrol/summary/detail", params=params) or {}

    async def ota_installable_devices(self, gid: int, pkg_name: str | None = None,
                                      group_type: str | None = None, version: str | None = None) -> list[dict]:
        """GET /otadevicemanager/group/{gid}/devices/caninstall (needs GetDevice).

        Online devices of the group whose agent tag matches the package and that do not already have
        this version, minus devices with an install of the package in progress. Pass pkg_name, or
        group_type + version. -> [{did, agentid, name, installable}].
        """
        params: dict[str, Any] = {}
        if pkg_name:
            params["pkgName"] = pkg_name
        else:
            params["groupType"] = group_type
            params["version"] = version
        data = await self._request("GET", f"/otadevicemanager/group/{gid}/devices/caninstall", params=params)
        return self._coat(data)

    async def ota_group_devices(self, gid: int, obtain_cnt: int = 200) -> list[dict]:
        """GET /otadevicemanager/group/{gid}/devices (needs EditProcess): the Portal's App > My Devices list.

        -> {"total", "startIndex", "devices": [{did, agentId, name, online, version,
        inProcess {downloadCnt, deployCnt}, software {available, total}, schedule {downloadCnt, deployCnt},
        packageCnt, newPackageCnt}]}. newPackageCnt (the red badge) is computed live per request for the
        caller's account: installed software (agent included) with a newer version in the repository.
        Deviceinfo.upgradeapp is instead a flag the Worker's storage scan refreshes now and then.
        """
        params = {"statusType": "ALL", "sortKey": "name", "sortType": "asc",
                  "startIndex": 0, "obtainCnt": obtain_cnt}
        data = await self._request("GET", f"/otadevicemanager/group/{gid}/devices", params=params)
        return [d for d in (data or {}).get("devices") or [] if isinstance(d, dict)]

    async def ota_device_packages(self, agent_id: str) -> list[dict]:
        """GET /packagecontrol/device/packages/install: the device's installed software vs the repository.

        Items (PackageToDeviceInfo, for the caller's account): pkgName = the NEWEST package's full name
        (what an install takes), pkgType, pkgVersion = installed version, versionMaxNum, versionIsMax,
        installedPkgName, title, category, icon (base64; dropped by callers). The Portal's newPackageCnt
        badge is the count of items with versionIsMax false.
        """
        data = await self._request("GET", "/packagecontrol/device/packages/install", params={"agentId": agent_id})
        return self._coat(data)

    async def ota_agent_upgrade_info(self, agent_id: str) -> dict:
        """GET /v1/devices/upgrade-info/{agentId} (needs GetDevice): the agent package the Portal's
        'upgrade agent' button installs -> {"stgId", "pkgVersion", "pkgName"}, or {} when the device's
        upgrade flag is false. That button sends pkgOwnerId 0."""
        return await self._request("GET", f"/v1/devices/upgrade-info/{agent_id}") or {}

    async def ota_install(self, agent_id: str, pkg_name: str, stg_id: int, pkg_owner_id: int) -> list[dict]:
        """POST /upgradecontrol/upgrader: download + deploy one package on one device (as the Portal's
        device page does). The server answers synchronously whether it ACCEPTED the job; the install
        itself runs asynchronously on the agent.

        -> [{"agentId", "name", "errorCode": EErrorCode name ("SUCCESS" = accepted), "oprtRetMsg"}].
        Refusals come back here too, e.g. DEVICE_OFFLINE, DEVICE_LOCKED, DEVICE_PROTECTED.
        """
        body = {"agentIds": [agent_id], "pkgName": pkg_name, "stgId": stg_id, "pkgOwnerId": pkg_owner_id}
        data = await self._request("POST", "/upgradecontrol/upgrader", json=body)
        return self._coat(data)

    async def ota_installable_apps(self, agent_id: str) -> list[dict]:
        """GET /packagecontrol/package/installable/brick?agentId=: apps the device supports and has not
        installed yet (the Portal's 'installable apps' tab), one per groupType.

        Items (PackageAppBrickInfo): groupType, ownerId, kind (APP / CONTAINER / SOLUTION), title,
        descriptionShort, icon (base64; dropped by callers), comId, comName.
        """
        data = await self._request("GET", "/packagecontrol/package/installable/brick", params={"agentId": agent_id})
        return self._coat(data)

    async def appstore_apps(self, kind: str = "APP", page_size: int = 100, page_no: int = 1) -> dict:
        """GET /packagecontrol/package/app/brick: the App Store's apps the caller can see (the Portal's App Store
        page), one per groupType, newest first. kind: APP / SOLUTION / IMAGE / LAYOUT / ALL.

        -> {"total": n, "e": [PackageAppBrickInfo: groupType, type, ownerId, kind, title, tag, descriptionShort,
        icon (base64; dropped by callers), comId, comName]}.
        """
        params = {"kind": kind, "pageSize": page_size, "no": page_no, "orderBy": "TS", "orderType": "DESC"}
        return await self._request("GET", "/packagecontrol/package/app/brick", params=params) or {}

    async def ota_app_latest_storages(self, group_type: str) -> list[dict]:
        """GET /packagecontrol/package/latest/storageinfo?groupType=: storages holding the app's newest
        version -> [{"stgId", "stgName"}] (the Portal preselects the first)."""
        data = await self._request("GET", "/packagecontrol/package/latest/storageinfo",
                                   params={"groupType": group_type})
        return self._coat(data)

    async def ota_app_versions(self, stg_id: int, group_type: str) -> list[dict]:
        """GET /packagecontrol/stg/{stgId}/version?groupType=: versions of an app in one storage ->
        [{"version", "platforms": [...], "signatures": [...], "description"?}]."""
        data = await self._request("GET", f"/packagecontrol/stg/{stg_id}/version", params={"groupType": group_type})
        return self._coat(data)

    async def ota_install_app(self, agent_id: str, group_type: str, version: str, stg_id: int,
                              pkg_owner_id: int) -> list[dict]:
        """POST /upgradecontrol/devgroup/upgrader: install an app by groupType + version on one device, exactly as
        the Portal's app page does ({agentIds:[one], gid:[], ..., filter:false}); the Worker picks the package
        matching the device's platform. Same response as ota_install."""
        body = {"agentIds": [agent_id], "gid": [], "groupType": group_type, "version": version,
                "pkgOwnerId": pkg_owner_id, "stgId": stg_id, "filter": False}
        data = await self._request("POST", "/upgradecontrol/devgroup/upgrader", json=body)
        return self._coat(data)

    async def ota_uninstall(self, agent_id: str, pkg_name: str, stg_id: int, pkg_owner_id: int) -> list[dict]:
        """DELETE /upgradecontrol/upgrader: uninstall one installed package from one device, as the Portal's
        'installed' tab does ({agentIds:[one], stgId: storageId, pkgOwnerId, pkgName: installedPkgName}).
        Same response as ota_install; the uninstall then runs on the agent (UNINSTALLING ...)."""
        body = {"agentIds": [agent_id], "stgId": stg_id, "pkgOwnerId": pkg_owner_id, "pkgName": pkg_name}
        data = await self._request("DELETE", "/upgradecontrol/upgrader", json=body)
        return self._coat(data)

    async def ota_image_packages(self, search_key: str = "", start_index: int = 0,
                                 obtain_cnt: int = 100) -> dict:
        """GET /packagecontrol/image/packages: OS image packages in the repository (the Portal's
        'OS Upgrade Packages' page), across all storages (stgId omitted = 0 = all) the caller can see.

        -> {"e": [PackageMetadataInfo: storageId, storageName/stgName, pkgOwnerId, pkgName, pkgType, pkgTag,
        pkgVersion, timeStamp, pkgTitle, pkgIcon (base64), verified, imgPlatform, imgBaseVer, imgBaseAlias,
        imgTargetVer, imgTargetAlias}], "totalCnt", "startIndex"}. searchKey matches the package name.
        """
        params = {"searchKey": search_key, "sortKey": "TS", "sortType": "DESC",
                  "startIndex": start_index, "obtainCnt": obtain_cnt}
        return await self._request("GET", "/packagecontrol/image/packages", params=params) or {}

    # ---- App Store publishing (Portal: App management > Add App) --------------------------------

    async def publish_storages(self) -> list[dict]:
        """GET /storagemanager/storages: OTA repositories -> [StorageInfo: id, storageName, protocol, master, ...].
        Uploads to a master storage are refused (INACCESSIBLE_STORAGE); the Portal hides them."""
        return self._coat(await self._request("GET", "/storagemanager/storages"))

    async def publish_os_tags(self) -> list[dict]:
        """GET /otadevicemanager/tagDevice (needs EditProcess): the Portal's 'Operating system' choices ->
        [{tag: sorted comma list e.g. 'win,x64', title: e.g. 'Windows (x64)', deviceInfos: [...]}]."""
        data = await self._request("GET", "/otadevicemanager/tagDevice") or {}
        return [t for t in data.get("tags") or [] if isinstance(t, dict)]

    async def publish_categories(self) -> list[dict]:
        """GET /packagecontrol/cluster/package/category -> [{pcid, category, title, description, list: [children]}].
        Package detail 'categories' takes the 'category' values, comma separated."""
        return self._coat(await self._request("GET", "/packagecontrol/cluster/package/category"))

    async def publish_companies(self) -> list[dict]:
        """GET /packagecontrol/cluster/package/company -> [{pcid, name, logo, description, website, ...}]."""
        return self._coat(await self._request("GET", "/packagecontrol/cluster/package/company"))

    async def publish_contacts(self) -> list[dict]:
        """GET /packagecontrol/contact -> [{cid, name, mail, canDel}] (the Portal preselects the first)."""
        return self._coat(await self._request("GET", "/packagecontrol/contact"))

    async def publish_type_valid(self, group_type: str) -> bool:
        """GET /packagecontrol/package/typeValid?pkgType=: whether an app id is still free for this account."""
        data = await self._request("GET", "/packagecontrol/package/typeValid", params={"pkgType": group_type}) or {}
        return bool(data.get("valid"))

    async def publish_upload_package(self, stg_id: int, path: str, timeout_sec: int) -> list[dict]:
        """POST /packagecontrol/package (multipart stgId + files): hands one package zip to the server, which then
        parses and uploads it to the storage asynchronously (follow with publish_upload_status).
        -> [PkgOprtResult: {name, pkgOwnerId, stgId, errorCode ('SUCCESS' = accepted), oprtRetMsg}]."""
        import os
        with open(path, "rb") as f:
            data = await self._request(
                "POST", "/packagecontrol/package", data={"stgId": str(stg_id)},
                files={"files": (os.path.basename(path), f, "application/zip")},
                timeout=httpx.Timeout(timeout_sec, connect=30))
        return self._coat(data)

    async def publish_upload_status(self, name: str, stg_id: int, pkg_owner_id: int) -> list[dict]:
        """GET /packagecontrol/byname/package/uploadstatus -> [PackageUploadStatusInfo: pkgName, status (EStatusCode
        name: PKG_PARSE_START/END, UPLOAD_START, UPLOADING, UPLOAD_END ...), errorCode, errorMessage, totalSize,
        transferedSize]. Empty once the server forgot the job (or before it registered it)."""
        params = {"name": name, "stgId": stg_id, "pkgOwnerId": pkg_owner_id}
        data = await self._request("GET", "/packagecontrol/byname/package/uploadstatus", params=params,
                                   headers=self._OTA_HEADERS)
        return self._coat(data)

    async def publish_package_info(self, name: str, stg_id: int) -> list[dict]:
        """GET /packagecontrol/byname/package: the stored package record, empty when it is not (yet) in the DB."""
        try:
            data = await self._request("GET", "/packagecontrol/byname/package", params={"name": name, "stgId": stg_id})
        except DeviceOnError as ex:
            if ex.status in (400, 404):
                return []
            raise
        return self._coat(data)

    async def publish_package_detail(self, fields: dict[str, str], icon: tuple[str, bytes, str] | None) -> dict:
        """POST /packagecontrol/package/detail (multipart): the App Store entry of a groupType (title, description,
        company, contact, icon ...), as the Portal's Add App wizard sends it after the upload.
        -> {groupType, pkgOwnerId, errorCode, oprtRetMsg}."""
        # Every field as its own part: with plain data= and no file httpx would send urlencoded, which the
        # endpoint (@Consumes multipart) rejects.
        parts: list[tuple[str, tuple]] = [(k, (None, v)) for k, v in fields.items()]
        if icon:
            parts.append(("icon", icon))
        return await self._request("POST", "/packagecontrol/package/detail", files=parts) or {}

    async def publish_app_detail(self, group_type: str) -> dict:
        """GET /packagecontrol/package/app?groupType=: the App Store entry (PackageAppInfo: groupType, title,
        categories[], description, keywords[], contact_id, comId, icon, image1..5 as data URLs, lastupdate,
        stgInfos ...). 400 'Not Found' when the account cannot see it."""
        return await self._request("GET", "/packagecontrol/package/app", params={"groupType": group_type}) or {}

    async def publish_update_detail(self, stg_id: int, group_type: str, fields: dict[str, str],
                                    icon: tuple[str, bytes, str] | None) -> dict:
        """PATCH /packagecontrol/package/detail?stgId=&groupType= (multipart), as the Portal's Edit App Information.
        Not a partial update: title, description, keywords, categories, contact, images and lastupdate are set from
        the form (missing = cleared), so callers send the current values back."""
        parts: list[tuple[str, tuple]] = [(k, (None, v)) for k, v in fields.items()]
        if icon:
            parts.append(("icon", icon))
        return await self._request("PATCH", "/packagecontrol/package/detail",
                                   params={"stgId": stg_id, "groupType": group_type}, files=parts) or {}

    async def publish_packages_by_type(self, stg_id: int, group_type: str) -> list[dict]:
        """GET /packagecontrol/bytype/package?type=&stgId=: the package files of an app (Portal: Version History)
        -> [PackageInfo: pkgName, pkgType, pkgVersion, ...]."""
        params = {"type": group_type, "stgId": stg_id, "startIndex": 0, "obtainCnt": 200}
        return self._coat(await self._request("GET", "/packagecontrol/bytype/package", params=params))

    async def publish_schedule_count(self, group_type: str) -> int:
        """GET /schedulecontrol/schedule/cnt?groupType=: OTA schedules that use an app (the Portal warns before a
        delete) -> totalCnt."""
        data = await self._request("GET", "/schedulecontrol/schedule/cnt", params={"groupType": group_type}) or {}
        return int(data.get("totalCnt") or 0)

    async def publish_delete_app(self, stg_id: int, group_type: str) -> list[dict]:
        """DELETE /packagecontrol/bytype/package?stgId=&groupType=: delete every package of an app the account owns
        in that storage (Portal: delete app). Asynchronous: follow publish_delete_status_type."""
        data = await self._request("DELETE", "/packagecontrol/bytype/package",
                                   params={"stgId": stg_id, "groupType": group_type})
        return self._coat(data)

    async def publish_delete_packages(self, stg_id: int, names: list[str]) -> list[dict]:
        """DELETE /packagecontrol/cluster/package?stgId=&names=..: delete package files (Portal: delete version).
        Asynchronous: follow publish_delete_status_names."""
        data = await self._request("DELETE", "/packagecontrol/cluster/package",
                                   params=[("stgId", stg_id)] + [("names", n) for n in names])
        return self._coat(data)

    async def publish_delete_status_type(self, stg_id: int, group_type: str) -> list[dict]:
        """GET /packagecontrol/bytype/package/deletestatus -> [{pkgType, status (DELETE_START/DELETE_END),
        errorCode, errorMessage}]; DELETE_END + SUCCESS also when the account owns no package of the app."""
        data = await self._request("GET", "/packagecontrol/bytype/package/deletestatus",
                                   params={"stgId": stg_id, "type": group_type}, headers=self._OTA_HEADERS)
        return self._coat(data)

    async def publish_delete_status_names(self, stg_id: int, names: list[str]) -> list[dict]:
        """GET /packagecontrol/cluster/package/deletestatus -> [{pkgName, status, errorCode, errorMessage}]."""
        data = await self._request("GET", "/packagecontrol/cluster/package/deletestatus",
                                   params=[("stgId", stg_id)] + [("names", n) for n in names],
                                   headers=self._OTA_HEADERS)
        return self._coat(data)

    async def ota_device_schedules(self, agent_id: str) -> list[dict]:
        """GET /schedulecontrol/somedevice/schedule: OTA schedules that apply to one device (own and group ones)."""
        data = await self._request("GET", "/schedulecontrol/somedevice/schedule", params={"agentId": agent_id})
        return self._coat(data)

    # ---- device log (Syslog plugin) -------------------------------------

    async def devlog_event_types(self, agent_id: str) -> list[str]:
        """GET /v1/devlog?agentId= -> {"eventTypes": ["Application", "System", ...]}."""
        data = await self._request("GET", "/v1/devlog", params={"agentId": agent_id})
        return list((data or {}).get("eventTypes") or [])

    async def request_devlog(self, agent_id: str, event: str, since_ms: int, until_ms: int) -> dict:
        """POST /v1/devlog/requests: the agent uploads the event log range to the portal's remote storage."""
        body = {"agentId": agent_id, "event": event, "st": since_ms, "et": until_ms}
        return await self._request("POST", "/v1/devlog/requests", json=body) or {}

    async def list_devlog_requests(self, agent_id: str, page_size: int = 5) -> list[dict]:
        """GET /v1/devlog/requests -> newest first: {id, event, filename, requestTime, responseTime, error}."""
        data = await self._request("GET", "/v1/devlog/requests", params={"agentId": agent_id, "pageSize": page_size})
        return list((data or {}).get("data") or [])

    async def download_devlog(self, request_id: int) -> bytes:
        """GET /v1/devlog/requests/{id}: either the file itself or JSON {"location": url}."""
        try:
            resp = await self._http.get(f"/v1/devlog/requests/{request_id}")
        except httpx.HTTPError as ex:
            raise DeviceOnError(0, f"devlog download failed: {ex}") from ex
        if resp.status_code >= 400:
            raise DeviceOnError(resp.status_code, f"GET /v1/devlog/requests/{request_id}", resp.text[:500])
        if "json" in (resp.headers.get("content-type") or ""):
            loc = (resp.json() or {}).get("location")
            if not loc:
                raise DeviceOnError(resp.status_code, "devlog download returned no location", resp.text[:500])
            try:
                async with httpx.AsyncClient(timeout=self._http.timeout, verify=self._verify) as h:
                    r2 = await h.get(loc)
            except httpx.HTTPError as ex:
                raise DeviceOnError(0, f"devlog file download failed: {ex}") from ex
            if r2.status_code >= 400:
                raise DeviceOnError(r2.status_code, "devlog file download", r2.text[:500])
            return r2.content
        return resp.content
