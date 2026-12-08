"""Tests of the 'security' toolset: winget id -> CPE mapping, NVD/KEV download + cache + rate limit, version
matching, and scan_app_vulnerabilities against the fake backend. NVD answers follow the CVE API 2.0 schema
(https://nvd.nist.gov/developers/vulnerabilities); KEV follows CISA's known_exploited_vulnerabilities.json.
"""

from __future__ import annotations

import dataclasses
import json
from urllib.parse import parse_qs

import httpx
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from deviceon_mcp.tools import register_toolsets
from deviceon_mcp.tools.security import cpe_map, nvd, scan

from fake_deviceon import AGENT_ID, DID, RELAY_AGENT_ID, RELAY_DID


def _cpe(vendor, product, version="*"):
    return f"cpe:2.3:a:{vendor}:{product}:{version}:*:*:*:*:*:*:*"


def _cve(cve_id, matches, score=None, metric="cvssMetricV31", status="Analyzed", extra_matches=()):
    metrics = {}
    if score is not None:
        sev = "HIGH" if score >= 7 else "MEDIUM"
        if metric == "cvssMetricV2":
            metrics[metric] = [{"source": "nvd@nist.gov", "type": "Primary", "baseSeverity": sev,
                                "cvssData": {"version": "2.0", "baseScore": score, "vectorString": "AV:N"}}]
        else:
            metrics[metric] = [{"source": "other@example.com", "type": "Secondary",
                                "cvssData": {"version": "3.1", "baseScore": 1.0, "baseSeverity": "LOW"}},
                               {"source": "nvd@nist.gov", "type": "Primary",
                                "cvssData": {"version": "3.1", "baseScore": score, "baseSeverity": sev,
                                             "vectorString": "CVSS:3.1/AV:L"}}]
    nodes = [{"operator": "OR", "negate": False, "cpeMatch": [{"vulnerable": True, "matchCriteriaId": "x", **m}
                                                             for m in matches]}]
    if extra_matches:
        # 'running on' Windows: an AND node with a non-vulnerable OS entry
        nodes.append({"operator": "OR", "negate": False, "cpeMatch": list(extra_matches)})
    return {"cve": {"id": cve_id, "published": "2025-01-25T05:15:09.987", "vulnStatus": status,
                    "descriptions": [{"lang": "es", "value": "x"}, {"lang": "en", "value": f"{cve_id} description"}],
                    "metrics": metrics, "configurations": [{"operator": "AND", "nodes": nodes}]}}


SEVENZIP = [
    _cve("CVE-2025-0411", [{"criteria": _cpe("7-zip", "7-zip"), "versionEndExcluding": "24.09"}], 7.0,
         extra_matches=[{"vulnerable": False, "criteria": "cpe:2.3:o:microsoft:windows:-:*:*:*:*:*:*:*"}]),
    _cve("CVE-2024-11477", [{"criteria": _cpe("7-zip", "7-zip"), "versionEndExcluding": "24.07"}], 7.8),
    _cve("CVE-2099-0001", [{"criteria": _cpe("7-zip", "7-zip")}], 9.8, status="Rejected"),
    _cve("CVE-2099-0002", [{"criteria": _cpe("7-zip", "p7zip"), "versionEndExcluding": "99"}], 9.8),
]
PUTTY = [
    _cve("CVE-2024-31497", [{"criteria": _cpe("putty", "putty"), "versionStartIncluding": "0.68",
                             "versionEndExcluding": "0.81"}], 5.9),
    _cve("CVE-2099-0100", [{"criteria": _cpe("putty", "putty", "0.80")}], 4.3, metric="cvssMetricV2"),
]
KEV = {"catalogVersion": "2026.12.01", "count": 1, "vulnerabilities": [
    {"cveID": "CVE-2025-0411", "vendorProject": "7-Zip", "product": "7-Zip", "dateAdded": "2025-02-06",
     "dueDate": "2025-02-27", "knownRansomwareCampaignUse": "Unknown", "requiredAction": "Apply mitigations."}]}


class FakeNvd:
    def __init__(self):
        self.products = {"cpe:2.3:a:7-zip:7-zip": SEVENZIP, "cpe:2.3:a:putty:putty": PUTTY}
        self.calls: list[dict] = []
        self.kev_calls = 0
        self.fail: dict[str, list[int]] = {}   # match string -> statuses to answer first
        self.kev_status = 200

    def handle(self, req: httpx.Request) -> httpx.Response:
        if str(req.url) == nvd.KEV_URL:
            self.kev_calls += 1
            return httpx.Response(self.kev_status, json=KEV)
        if str(req.url).startswith(nvd.NVD_URL):
            q = {k: v[0] for k, v in parse_qs(req.url.query.decode()).items()}
            self.calls.append({**q, "apiKey": req.headers.get("apiKey")})
            match = q["virtualMatchString"]
            pending = self.fail.get(match)
            if pending:
                return httpx.Response(pending.pop(0), text="busy")
            rows = self.products.get(match, [])
            start, size = int(q["startIndex"]), int(q["resultsPerPage"])
            return httpx.Response(200, json={"resultsPerPage": size, "startIndex": start, "totalResults": len(rows),
                                             "format": "NVD_CVE", "version": "2.0",
                                             "vulnerabilities": rows[start:start + size]})
        return httpx.Response(404)


@pytest.fixture
def fnvd():
    return FakeNvd()


@pytest.fixture
async def sdeps(deps, fnvd, tmp_path):
    deps.settings = dataclasses.replace(deps.settings, publish_cache_dir=str(tmp_path / "cache"))
    deps.web = httpx.AsyncClient(transport=httpx.MockTransport(fnvd.handle))
    yield deps
    await deps.web.aclose()


def _store(fake):
    fake.store_apps = [
        {"groupType": "7Zip", "title": "7-Zip", "kind": "APP", "ownerId": 77, "icon": "AAAA"},
        {"groupType": "PuTTY", "title": "PuTTY", "kind": "APP", "ownerId": 77},
        {"groupType": "ContosoEditor", "title": "Contoso Editor", "kind": "APP", "ownerId": 77},
        {"groupType": "Board", "title": "Board", "kind": "SOLUTION", "ownerId": 77},
    ]
    for gt, versions in (("7Zip", ["24.07.0", "24.09.0"]), ("PuTTY", ["0.80.0", "0.81.0"]),
                         ("ContosoEditor", ["4.1.0"])):
        fake.ota_app_storages[gt] = [{"stgId": 2, "stgName": "Factory Repo"}]
        fake.ota_app_versions[(2, gt)] = [{"version": v, "platforms": ["win,x64"]} for v in versions]
    fake.ota_device_packages[AGENT_ID] = [
        {"pkgType": "7Zip(win,x64)", "title": "7-Zip", "pkgVersion": "24.07.0", "versionIsMax": False},
        {"pkgType": "PuTTY(win,x64)", "title": "PuTTY", "pkgVersion": "0.80.0", "versionIsMax": False},
        {"pkgType": "WISEAgent", "title": "WISEAgent", "pkgVersion": "1.5.2"},
    ]
    fake.ota_device_packages[RELAY_AGENT_ID] = [
        {"pkgType": "7Zip(win,x64)", "title": "7-Zip", "pkgVersion": "24.09.0", "versionIsMax": True},
        {"pkgType": "ContosoEditor(win,x64)", "title": "Contoso Editor", "pkgVersion": "4.1.0"},
    ]


def _app(out, app_id):
    return next(a for a in out["apps"] if a["app_id"] == app_id)


def _ver(app, version):
    return next(v for v in app["versions"] if v["version"] == version)


# ---- pure helpers ---------------------------------------------------------------------------------

def test_cpe_mapping_by_title_app_id_and_overrides():
    e = cpe_map.BUILTIN
    assert cpe_map.resolve(e, "7Zip", "7-Zip").cpe == "cpe:2.3:a:7-zip:7-zip"
    # the App Store app id of 'Notepad++' is 'Notepad' (ASCII letters only): the title decides
    m = cpe_map.resolve(e, "Notepad", "Notepad++")
    assert m.cpe == r"cpe:2.3:a:notepad-plus-plus:notepad\+\+" and m.winget_id == "Notepad++.Notepad++"
    assert cpe_map.resolve(e, "Notepad", "Notepad") is None          # Windows Notepad is not Notepad++
    assert cpe_map.resolve(e, "Python312", "Python 3.12").product == "python"
    assert cpe_map.resolve(e, "ChromeRemoteDesktop", "Chrome Remote Desktop") is None
    assert cpe_map.resolve(e, "ContosoEditor", "Contoso Editor") is None
    over = {"Contoso Editor": "cpe:2.3:a:contoso:editor"}
    assert cpe_map.resolve(e, "ContosoEditor", "Contoso Editor", over).cpe == "cpe:2.3:a:contoso:editor"
    assert cpe_map.resolve(e, "Tool7", "My 7z", {"Tool7": "7zip.7zip"}).source == "app_map (winget id)"
    with pytest.raises(ToolError, match="not in the CPE table"):
        cpe_map.resolve(e, "X", "X", {"X": "Contoso.Unknown"})
    with pytest.raises(ToolError, match="not an application CPE"):
        cpe_map.split_cpe("cpe:2.3:o:microsoft:windows")
    assert cpe_map.by_winget_id(e, "python.python.3.13").cpe == "python:python"


def test_cpe_map_file(tmp_path):
    p = tmp_path / "map.json"
    p.write_text(json.dumps([{"winget_id": "Contoso.Editor", "cpe": "cpe:2.3:a:contoso:editor",
                              "names": ["Contoso Editor"]}]), encoding="utf-8")
    entries = cpe_map.load_entries(str(p))
    assert cpe_map.resolve(entries, "ContosoEditor", "Contoso Editor").cpe == "cpe:2.3:a:contoso:editor"
    p.write_text(json.dumps({"Contoso.Mail": "contoso:mail"}), encoding="utf-8")
    assert cpe_map.by_winget_id(cpe_map.load_entries(str(p)), "Contoso.Mail").cpe == "contoso:mail"
    p.write_text("[{\"cpe\": \"a:b\"}]", encoding="utf-8")
    with pytest.raises(ToolError, match="winget_id and cpe"):
        cpe_map.load_entries(str(p))


def test_version_matching():
    rng = {"version": "*", "versionStartIncluding": "0.68", "versionEndExcluding": "0.81"}
    assert nvd.match_affects(nvd.vparts("0.80.0"), rng)
    assert nvd.match_affects(nvd.vparts("0.68"), rng)
    assert not nvd.match_affects(nvd.vparts("0.81.0"), rng)      # '0.81' == '0.81.0'
    assert not nvd.match_affects(nvd.vparts("0.67"), rng)
    assert nvd.match_affects(nvd.vparts("24.8.0"), {"version": "*", "versionEndIncluding": "24.08"})
    assert not nvd.match_affects(nvd.vparts("1.9"), {"version": "*", "versionStartExcluding": "1.9"})
    assert nvd.match_affects(nvd.vparts("1.10"), {"version": "*", "versionStartExcluding": "1.9"})
    assert nvd.match_affects(nvd.vparts("5.0"), {"version": "*"})     # no bounds: every version
    assert not nvd.match_affects(nvd.vparts("5.0"), {"version": "-"})
    assert nvd.match_affects(nvd.vparts("0.80.0"), {"version": "0.80"})
    cve = {"matches": [{"version": "*", "versionEndExcluding": "2.0"}, {"version": "*", "versionStartIncluding": "3.0",
                                                                         "versionEndExcluding": "3.2"}]}
    assert nvd.affects("3.1", cve) == (True, "3.2")
    assert nvd.affects("2.5", cve) == (False, None)
    assert nvd.affects("unknown", cve) == (False, None)
    assert nvd.affects("1.0", {"matches": [{"version": "*", "versionEndIncluding": "1.0"}]}) == (True, None)


def test_compact_cve_keeps_only_the_product():
    c = nvd.compact_cve(SEVENZIP[0], "7-zip", "7-zip")
    assert c["matches"] == [{"versionEndExcluding": "24.09", "version": "*"}]   # the Windows entry is dropped
    assert c["cvss"]["score"] == 7.0 and c["cvss"]["source"] == "nvd@nist.gov"
    assert c["summary"] == "CVE-2025-0411 description"
    assert nvd.compact_cve(SEVENZIP[2], "7-zip", "7-zip") is None    # rejected
    assert nvd.compact_cve(SEVENZIP[3], "7-zip", "7-zip") is None    # other product
    assert nvd.compact_cve(PUTTY[1], "putty", "putty")["cvss"]["version"] == "2.0"
    assert [nvd.severity_of(x) for x in (9.8, 7.0, 6.9, 0.1, 0.0, None)] ==         ["CRITICAL", "HIGH", "MEDIUM", "LOW", "NONE", None]
    bare = {"cvssMetricV31": [{"type": "Primary", "cvssData": {"baseScore": 9.1}}]}
    assert nvd._cvss(bare)["severity"] == "CRITICAL"              # rating derived when NVD gives none


# ---- NVD / KEV access ------------------------------------------------------------------------------

async def test_rate_limit_without_and_with_key(sdeps, fake):
    t0 = fake.now
    for _ in range(5):
        await nvd._throttle(sdeps)
    assert fake.now == t0                         # 5 requests fit in one window
    await nvd._throttle(sdeps)
    assert fake.now - t0 >= 30_000                # the 6th waits for the window

    sdeps.security = None
    sdeps.settings = dataclasses.replace(sdeps.settings, nvd_api_key="k")
    t1 = fake.now
    for _ in range(50):
        await nvd._throttle(sdeps)
    assert fake.now == t1


async def test_product_cves_pages_retries_caches(sdeps, fnvd, fake, monkeypatch):
    monkeypatch.setattr(nvd, "PAGE_SIZE", 1)
    fnvd.fail["cpe:2.3:a:7-zip:7-zip"] = [403, 503]
    sdeps.settings = dataclasses.replace(sdeps.settings, nvd_api_key="secret-key")
    cves, info = await nvd.product_cves(sdeps, "7-zip", "7-zip")
    assert [c["id"] for c in cves] == ["CVE-2025-0411", "CVE-2024-11477"]
    assert info["cached"] is False
    assert len(fnvd.calls) == 2 + 4               # two refused tries, then 4 pages of one CVE
    assert all(c["apiKey"] == "secret-key" for c in fnvd.calls)
    cves2, info2 = await nvd.product_cves(sdeps, "7-zip", "7-zip")
    assert info2["cached"] is True and cves2 == cves and len(fnvd.calls) == 6
    fake.now += 24 * 3600 * 1000                  # the cache expires after a day
    await nvd.product_cves(sdeps, "7-zip", "7-zip")
    assert len(fnvd.calls) == 10
    await nvd.product_cves(sdeps, "7-zip", "7-zip", refresh=True)
    assert len(fnvd.calls) == 14


async def test_product_cves_gives_up(sdeps, fnvd):
    fnvd.fail["cpe:2.3:a:putty:putty"] = [429] * 10
    with pytest.raises(nvd.NvdError, match="did not answer after 4 tries"):
        await nvd.product_cves(sdeps, "putty", "putty")


async def test_kev_catalog_cached(sdeps, fnvd):
    items, info = await nvd.kev_catalog(sdeps)
    assert items["CVE-2025-0411"]["due_date"] == "2025-02-27" and info["catalog_version"] == "2026.12.01"
    await nvd.kev_catalog(sdeps)
    assert fnvd.kev_calls == 1


# ---- the scan ---------------------------------------------------------------------------------------

async def test_scan_store_and_devices(sdeps, fake, fnvd):
    _store(fake)
    out = await scan.scan_app_vulnerabilities(sdeps)
    s = out["summary"]
    assert s == {"apps_in_store": 3, "apps_checked": 2, "apps_unmapped": 1, "vulnerable_apps": 2, "cves": 3,
                 "cves_by_severity": {"HIGH": 1, "MEDIUM": 2}, "kev_cves": 1, "devices_scanned": 2, "devices_total": 2, "affected_devices": 1}
    assert [a["app_id"] for a in out["apps"]] == ["7Zip", "PuTTY"]          # KEV first

    z = _app(out, "7Zip")
    assert z["cpe"] == "cpe:2.3:a:7-zip:7-zip" and z["winget_id"] == "7zip.7zip"
    assert z["latest_store_version"] == "24.09.0" and z["kev_cves"] == ["CVE-2025-0411"]
    old = _ver(z, "24.07.0")
    assert old["device_count"] == 1 and old["devices"][0]["did"] == DID
    assert [c["cve"] for c in old["cves"]] == ["CVE-2025-0411"]              # 24.07 is the fix of CVE-2024-11477
    c = old["cves"][0]
    assert c["in_kev"] is True and c["cvss"] == 7.0 and c["fixed_in"] == "24.09"
    assert c["kev"]["due_date"] == "2025-02-27" and c["severity"] == "HIGH"
    assert old["max_severity"] == "HIGH" and old["severity_counts"] == {"HIGH": 1}
    assert z["max_severity"] == "HIGH"
    assert old["upgrade_to_at_least"] == "24.09" and old["latest_store_version_fixes_all"] is True
    new = _ver(z, "24.09.0")
    assert new["cve_count"] == 0 and new["devices"][0]["did"] == RELAY_DID

    p = _app(out, "PuTTY")
    v = _ver(p, "0.80.0")
    assert [c["cve"] for c in v["cves"]] == ["CVE-2024-31497", "CVE-2099-0100"]
    assert v["cves"][1]["fixed_in"] is None and v["cves"][1]["cvss_version"] == "2.0"
    assert v["upgrade_to_at_least"] == "0.81" and v["fix_known_for_all"] is False
    assert v["max_severity"] == "MEDIUM" and v["severity_counts"] == {"MEDIUM": 2}
    assert _ver(p, "0.81.0")["cve_count"] == 0

    assert out["unmapped_apps"] == [{"app_id": "ContosoEditor", "title": "Contoso Editor", "installed_on": 1}]
    assert not any(a["app_id"] == "WISEAgent" for a in out["apps"] + out["unmapped_apps"])
    assert out["sources"]["nvd"]["products_fetched"] == 2
    assert len(fnvd.calls) == 2 and all(c["apiKey"] is None for c in fnvd.calls)

    again = await scan.scan_app_vulnerabilities(sdeps)
    assert len(fnvd.calls) == 2 and fnvd.kev_calls == 1                     # both from the 24 h cache
    assert again["sources"]["nvd"]["products_from_cache"] == 2


async def test_scan_filters_and_options(sdeps, fake, fnvd):
    _store(fake)
    out = await scan.scan_app_vulnerabilities(sdeps, apps=["putty"], include_devices=False, min_cvss=5.0)
    assert [a["app_id"] for a in out["apps"]] == ["PuTTY"] and out["summary"]["devices_scanned"] == 0
    v = _ver(out["apps"][0], "0.80.0")
    assert [c["cve"] for c in v["cves"]] == ["CVE-2024-31497"] and "devices" not in v
    assert [c["virtualMatchString"] for c in fnvd.calls] == ["cpe:2.3:a:putty:putty"]

    out = await scan.scan_app_vulnerabilities(sdeps, max_cves=1, app_map={"ContosoEditor": "contoso:editor"})
    assert _ver(_app(out, "PuTTY"), "0.80.0")["cves_omitted"] == 1
    assert _app(out, "ContosoEditor")["status"] == "no_known_cves" and out["unmapped_apps"] == []

    out = await scan.scan_app_vulnerabilities(sdeps, device_filter=fake._relay()["name"])
    assert out["summary"]["devices_scanned"] == 1 and out["summary"]["affected_devices"] == 0

    with pytest.raises(ToolError, match="none of Nope"):
        await scan.scan_app_vulnerabilities(sdeps, apps=["Nope"])


async def test_scan_reports_source_failures(sdeps, fake, fnvd):
    _store(fake)
    fnvd.kev_status = 500
    fnvd.fail["cpe:2.3:a:putty:putty"] = [500] * 10
    out = await scan.scan_app_vulnerabilities(sdeps)
    assert _app(out, "PuTTY")["status"] == "error" and "did not answer" in _app(out, "PuTTY")["error"]
    z = _app(out, "7Zip")
    assert z["status"] == "vulnerable" and _ver(z, "24.07.0")["cves"][0]["in_kev"] is None
    assert out["summary"]["kev_cves"] is None
    assert any("KEV catalog unavailable" in n for n in out["notes"])


async def test_security_toolset_is_read_only(sdeps, fake):
    _store(fake)
    mcp = FastMCP("t")
    assert register_toolsets(mcp, sdeps, ("security",)) == ["common", "security"]
    tools = {t.name: t for t in await mcp.list_tools()}
    assert set(tools) == {"list_devices", "scan_app_vulnerabilities"}
    t = tools["scan_app_vulnerabilities"]
    assert t.annotations.readOnlyHint is True and t.annotations.openWorldHint is True
    out = await mcp.call_tool("scan_app_vulnerabilities", {"apps": ["7-Zip"], "include_devices": False})
    content = out[0] if isinstance(out, tuple) else out
    payload = json.loads(content[0].text)
    assert payload["apps"][0]["kev_cves"] == ["CVE-2025-0411"]
