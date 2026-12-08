"""scan_app_vulnerabilities: App Store apps and the versions on devices, checked against NVD and CISA KEV.

1. App Store apps: GET /packagecontrol/package/app/brick?kind=APP (paged), each app's versions from
   package/latest/storageinfo + stg/{stgId}/version (the storage with the newest version).
2. Installed versions: every device (GET /v1/devicegroups/devices, paged) -> GET /packagecontrol/device/packages/install
   (pkgType '<groupType>(<tag>)', pkgVersion = installed version). The DeviceOn agent is skipped.
3. Each app -> CPE via cpe_map (title / app id -> winget id -> vendor:product); unmapped apps are listed, not guessed.
4. Each mapped product's CVEs from NVD (cached 24 h), each version matched with nvd.affects(), each CVE looked up in
   the KEV catalog.
Everything here is deterministic; the model only explains the result and plans what to do.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from mcp.server.fastmcp.exceptions import ToolError

from ...client import DeviceOnError
from ...deps import Deps
from ..common.devices import agent_id, device_ref
from ..ota.status import _AGENT_TYPE
from . import cpe_map, nvd

DEVICE_PAGE = 100
APP_PAGE = 100
MAX_APP_PAGES = 20
CONCURRENCY = 8
MAX_DEVICES_LISTED = 50     # per version; device_count always has the full number


async def _store_apps(deps: Deps) -> list[dict]:
    out: list[dict] = []
    for page in range(1, MAX_APP_PAGES + 1):
        try:
            data = await deps.client.appstore_apps("APP", APP_PAGE, page)
        except DeviceOnError as ex:
            raise ToolError(f"cannot read the App Store apps: {ex}") from ex
        rows = [r for r in (data or {}).get("e") or [] if isinstance(r, dict) and r.get("groupType")]
        out += rows
        if len(rows) < APP_PAGE or len(out) >= int((data or {}).get("total") or 0):
            break
    seen, uniq = set(), []
    for r in out:
        if r["groupType"] not in seen:
            seen.add(r["groupType"])
            uniq.append(r)
    return uniq


async def _store_versions(deps: Deps, group_type: str) -> list[str]:
    storages = await deps.client.ota_app_latest_storages(group_type)
    if not storages or storages[0].get("stgId") is None:
        return []
    rows = await deps.client.ota_app_versions(storages[0]["stgId"], group_type)
    vs = {str(r["version"]) for r in rows if r.get("version")}
    return sorted(vs, key=lambda v: nvd.vparts(v) or (), reverse=True)


async def _devices(deps: Deps, name_filter: str | None, max_devices: int) -> tuple[list[dict], int]:
    devs: list[dict] = []
    total = 0
    page = 1
    while len(devs) < max_devices:
        try:
            data = await deps.client.list_devices(like=name_filter or None, page_size=DEVICE_PAGE, page_no=page)
        except DeviceOnError as ex:
            raise ToolError(f"cannot list devices: {ex}") from ex
        rows = [d for d in (data or {}).get("devices") or [] if isinstance(d, dict)]
        total = int((data or {}).get("total") or len(rows))
        devs += rows
        if len(rows) < DEVICE_PAGE or len(devs) >= total:
            break
        page += 1
    return devs[:max_devices], total


async def _installed(deps: Deps, devs: list[dict]) -> tuple[list[tuple[dict, list[dict]]], list[dict]]:
    sem = asyncio.Semaphore(CONCURRENCY)
    failed: list[dict] = []

    async def one(dev: dict):
        aid = agent_id(dev)
        if not aid:
            return dev, []
        async with sem:
            try:
                return dev, await deps.client.ota_device_packages(aid)
            except DeviceOnError as ex:
                failed.append({**device_ref(dev), "error": str(ex)[:200]})
                return dev, []

    return list(await asyncio.gather(*(one(d) for d in devs))), failed


def _is_agent(p: dict) -> bool:
    return bool(_AGENT_TYPE.match(p.get("pkgType") or "") or _AGENT_TYPE.match(p.get("installedPkgName") or ""))


def _group_type(p: dict) -> str:
    return str(p.get("pkgType") or p.get("pkgGroup") or "").split("(")[0].strip()


def _cve_item(cve: dict, fixed: str | None, kev: dict | None, kev_ok: bool) -> dict:
    c = cve.get("cvss") or {}
    k = (kev or {}).get(cve["id"]) if kev_ok else None
    item = {"cve": cve["id"], "cvss": c.get("score"), "severity": c.get("severity"),
            "cvss_version": c.get("version"), "in_kev": (k is not None) if kev_ok else None,
            "fixed_in": fixed, "published": cve.get("published"), "summary": cve.get("summary"),
            "url": f"https://nvd.nist.gov/vuln/detail/{cve['id']}"}
    if k:
        item["kev"] = {kk: vv for kk, vv in k.items() if vv}
    return {kk: vv for kk, vv in item.items() if vv is not None or kk in ("in_kev", "fixed_in", "cvss")}


def _max_severity(cves: list[dict]) -> str | None:
    sevs = [c.get("severity") for c in cves if c.get("severity") in nvd.SEVERITY_ORDER]
    return min(sevs, key=nvd.SEVERITY_ORDER.index) if sevs else None


def _severity_counts(cves: list[dict]) -> dict[str, int]:
    """{'CRITICAL': n, 'HIGH': n, ...} in severity order, only non-zero; no score = 'UNKNOWN'."""
    out = {s: 0 for s in (*nvd.SEVERITY_ORDER, "UNKNOWN")}
    for c in cves:
        sev = c.get("severity")
        out[sev if sev in out else "UNKNOWN"] += 1
    return {k: v for k, v in out.items() if v}


def _sort_key(c: dict) -> tuple:
    return (0 if c.get("in_kev") else 1, -(c.get("cvss") or 0), c["cve"])


def _version_finding(version: str, cves: list[dict], kev: dict, kev_ok: bool, min_cvss: float) -> list[dict]:
    out = []
    for cve in cves:
        hit, fixed = nvd.affects(version, cve)
        if not hit:
            continue
        item = _cve_item(cve, fixed, kev, kev_ok)
        if (item.get("cvss") or 0) < min_cvss and not item.get("in_kev"):
            continue
        out.append(item)
    out.sort(key=_sort_key)
    return out


def _upgrade_target(cves: list[dict]) -> tuple[str | None, bool]:
    """(lowest version that fixes every CVE listed, whether NVD names a fix for all of them)."""
    fixes = [c.get("fixed_in") for c in cves]
    known = [f for f in fixes if f]
    if not known:
        return None, False
    return max(known, key=lambda f: nvd.vparts(f) or ()), len(known) == len(fixes)


def _matches_filter(wanted: list[str] | None, app_id: str, title: str | None) -> bool:
    if not wanted:
        return True
    keys = {cpe_map.norm(app_id), cpe_map.norm(title or "")}
    return any(cpe_map.norm(w) in keys for w in wanted)


async def scan_app_vulnerabilities(
    deps: Deps,
    apps: list[str] | None = None,
    device_filter: str | None = None,
    include_devices: bool = True,
    min_cvss: float = 0.0,
    max_cves: int = 20,
    max_devices: int = 500,
    app_map: dict[str, str] | None = None,
    refresh: bool = False,
) -> dict:
    max_cves = max(1, min(int(max_cves), 200))
    max_devices = max(1, min(int(max_devices), 5000))
    entries = cpe_map.load_entries(deps.settings.cpe_map_file)
    notes: list[str] = []

    # -- 1. App Store apps --------------------------------------------------------------------------
    store = await _store_apps(deps)
    catalog: dict[str, dict] = {}       # groupType (lower) -> app record
    for a in store:
        if _matches_filter(apps, a["groupType"], a.get("title")):
            catalog[a["groupType"].lower()] = {"app_id": a["groupType"], "title": a.get("title"),
                                               "in_store": True, "installs": {}}

    # -- 2. installed versions ----------------------------------------------------------------------
    devices_scanned, devices_total, device_errors = 0, 0, []
    if include_devices:
        devs, devices_total = await _devices(deps, device_filter, max_devices)
        results, device_errors = await _installed(deps, devs)
        devices_scanned = len(devs)
        if devices_total > len(devs):
            notes.append(f"Scanned {len(devs)} of {devices_total} devices (max_devices={max_devices}).")
        for dev, pkgs in results:
            for p in pkgs:
                if _is_agent(p):
                    continue
                gt = _group_type(p)
                ver = str(p.get("pkgVersion") or "").strip()
                if not gt or not ver:
                    continue
                rec = catalog.get(gt.lower())
                if rec is None:
                    if not _matches_filter(apps, gt, p.get("title")):
                        continue
                    rec = catalog[gt.lower()] = {"app_id": gt, "title": p.get("title"), "in_store": False,
                                                 "installs": {}}
                rec["installs"].setdefault(ver, []).append(device_ref(dev))

    if apps and not catalog:
        raise ToolError("none of " + ", ".join(apps) + " is in the App Store or installed on the scanned devices.")

    # -- 3. CPE mapping and App Store versions ------------------------------------------------------
    mapped: list[tuple[dict, cpe_map.Mapping]] = []
    unmapped: list[dict] = []
    for rec in catalog.values():
        m = cpe_map.resolve(entries, rec["app_id"], rec.get("title"), app_map)
        if m is None:
            unmapped.append({"app_id": rec["app_id"], "title": rec.get("title"),
                             "installed_on": sum(len(v) for v in rec["installs"].values())})
            continue
        if rec["in_store"]:
            try:
                rec["store_versions"] = await _store_versions(deps, rec["app_id"])
            except DeviceOnError as ex:
                rec["store_versions"] = []
                rec["store_error"] = f"cannot read the App Store versions: {ex}"[:200]
        else:
            rec["store_versions"] = []
        mapped.append((rec, m))

    # -- 4. NVD + KEV -------------------------------------------------------------------------------
    kev_ok, kev, kev_info = True, {}, {}
    if mapped:
        try:
            kev, kev_info = await nvd.kev_catalog(deps, refresh)
        except nvd.NvdError as ex:
            kev_ok, kev_info = False, {"error": str(ex)}
            notes.append(f"CISA KEV catalog unavailable ({ex}); in_kev is null.")
    product_cache: dict[tuple[str, str], tuple[list[dict], dict] | Exception] = {}
    nvd_fetched, nvd_cached = 0, 0
    affected_all: set = set()
    all_cves: dict[str, dict] = {}
    all_kev: set = set()

    out_apps = []
    for rec, m in mapped:
        key = (m.vendor, m.product)
        if key not in product_cache:
            try:
                product_cache[key] = await nvd.product_cves(deps, m.vendor, m.product, refresh)
                if product_cache[key][1]["cached"]:
                    nvd_cached += 1
                else:
                    nvd_fetched += 1
            except nvd.NvdError as ex:
                product_cache[key] = ex
        app_out: dict[str, Any] = {"app_id": rec["app_id"], "title": rec.get("title"), "in_store": rec["in_store"],
                                   "winget_id": m.winget_id, "cpe": m.cpe, "mapping": m.source}
        store_versions = rec.get("store_versions") or []
        latest = store_versions[0] if store_versions else None
        app_out["latest_store_version"] = latest
        app_out["store_versions"] = store_versions
        if rec.get("store_error"):
            app_out["store_error"] = rec["store_error"]
        got = product_cache[key]
        if isinstance(got, Exception):
            app_out.update({"status": "error", "error": str(got)})
            out_apps.append(app_out)
            continue
        cves, info = got
        app_out["nvd_cves_for_product"] = info["total"]

        versions = sorted(set(store_versions) | set(rec["installs"]), key=lambda v: nvd.vparts(v) or (),
                          reverse=True)
        latest_ids = ({c["cve"] for c in _version_finding(latest, cves, kev, kev_ok, 0.0)} if latest else set())
        findings = []
        app_dids: set = set()
        app_kev: set = set()
        app_cves: dict[str, dict] = {}
        for ver in versions:
            hits = _version_finding(ver, cves, kev, kev_ok, min_cvss)
            devs = rec["installs"].get(ver, [])
            f: dict[str, Any] = {"version": ver, "in_store": ver in store_versions, "device_count": len(devs)}
            if nvd.vparts(ver) is None:
                f["note"] = "version has no digits; cannot be compared with NVD ranges"
            if devs:
                f["devices"] = sorted(devs, key=lambda d: str(d.get("name")))[:MAX_DEVICES_LISTED]
            f["cve_count"] = len(hits)
            if hits:
                app_dids |= {d["did"] for d in devs}
                app_kev |= {c["cve"] for c in hits if c.get("in_kev")}
                all_cves.update({c["cve"]: c for c in hits})
                app_cves.update({c["cve"]: c for c in hits})
                f["kev_count"] = sum(1 for c in hits if c.get("in_kev"))
                f["max_cvss"] = max((c.get("cvss") or 0) for c in hits)
                f["max_severity"] = _max_severity(hits)
                f["severity_counts"] = _severity_counts(hits)
                target, complete = _upgrade_target(hits)
                f["upgrade_to_at_least"] = target
                f["fix_known_for_all"] = complete
                if latest:
                    remaining = [c["cve"] for c in hits if c["cve"] in latest_ids]
                    f["latest_store_version_fixes_all"] = not remaining
                    if remaining:
                        f["still_in_latest_store_version"] = remaining[:max_cves]
                f["cves"] = hits[:max_cves]
                if len(hits) > max_cves:
                    f["cves_omitted"] = len(hits) - max_cves
            findings.append(f)
        app_out["versions"] = findings
        vulnerable = [f for f in findings if f["cve_count"]]
        app_out["status"] = "vulnerable" if vulnerable else "no_known_cves"
        app_out["affected_devices"] = len(app_dids)
        app_out["kev_cves"] = sorted(app_kev)
        affected_all |= app_dids
        all_kev |= app_kev
        app_out["max_cvss"] = max((f.get("max_cvss") or 0 for f in vulnerable), default=None)
        app_out["max_severity"] = _max_severity(list(app_cves.values()))
        if app_cves:
            app_out["severity_counts"] = _severity_counts(list(app_cves.values()))
        out_apps.append(app_out)

    out_apps.sort(key=lambda a: ({"vulnerable": 0, "error": 1}.get(a["status"], 2), -len(a.get("kev_cves") or []),
                                 -(a.get("max_cvss") or 0), str(a["app_id"]).lower()))

    vuln_apps = [a for a in out_apps if a["status"] == "vulnerable"]
    if unmapped:
        notes.append("Unmapped apps were NOT checked: they are not in the winget->CPE table. Pass app_map "
                     "{app id: winget id or 'cpe:2.3:a:vendor:product'} or extend DEVICEON_CPE_MAP to include them.")
    if device_errors:
        notes.append(f"{len(device_errors)} device(s) could not be read; their installs are missing.")
    notes.append("Matching is by version ranges in NVD's CPE configurations, ignoring 'running on' platform "
                 "conditions; fixed_in is NVD's versionEndExcluding (null = NVD names no fixed version).")
    if not deps.settings.nvd_api_key and nvd_fetched:
        notes.append("No NVD_API_KEY: NVD allows 5 requests per 30 s, so the first scan of many apps is slow.")

    return {
        "scanned_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "summary": {
            "apps_in_store": len(store), "apps_checked": len(out_apps), "apps_unmapped": len(unmapped),
            "vulnerable_apps": len(vuln_apps), "cves": len(all_cves),
            "cves_by_severity": _severity_counts(list(all_cves.values())),
            "kev_cves": len(all_kev) if kev_ok else None,
            "devices_scanned": devices_scanned, "devices_total": devices_total,
            "affected_devices": len(affected_all),
        },
        "apps": out_apps,
        "unmapped_apps": sorted(unmapped, key=lambda u: -u["installed_on"]),
        **({"device_errors": device_errors[:20]} if device_errors else {}),
        "sources": {
            "nvd": {"api": nvd.NVD_URL, "api_key": bool(deps.settings.nvd_api_key), "products_fetched": nvd_fetched,
                    "products_from_cache": nvd_cached, "cache_hours": nvd.CACHE_TTL_SEC // 3600},
            "kev": {"url": nvd.KEV_URL, **kev_info},
        },
        "notes": notes,
    }
