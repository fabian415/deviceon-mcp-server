"""NVD CVE API 2.0 and the CISA KEV catalog: download, cache for 24 h, and decide which versions a CVE affects.

- CVEs: GET https://services.nvd.nist.gov/rest/json/cves/2.0?virtualMatchString=cpe:2.3:a:<vendor>:<product>
  returns every CVE whose configurations name that product (paged, up to 2000 per page). One download per product,
  then versions are matched locally against the cpeMatch ranges (versionStart/End Including/Excluding), so the
  answer is deterministic and one cached list serves every version. Optional API key (header 'apiKey', env
  NVD_API_KEY): NVD allows 5 requests per rolling 30 s without one, 50 with one; a limiter enforces that.
- KEV: https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json (one file).

Both are cached as JSON files under <DEVICEON_PUBLISH_CACHE_DIR>/security for 24 h (the cache keeps only the fields
used here). The model never decides whether a version is vulnerable: affects() does.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from ...deps import Deps

log = logging.getLogger("deviceon_mcp.security")

NVD_URL = "https://services.nvd.nist.gov/rest/json/cves/2.0"
KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
CACHE_TTL_SEC = 24 * 3600
WINDOW_SEC = 30.0
LIMIT_NO_KEY = 5
LIMIT_WITH_KEY = 50
PAGE_SIZE = 2000
MAX_PAGES = 20             # 40 000 CVEs: far above any single product
RETRIES = 3                # on 403 / 429 / 5xx (NVD answers 403 when the rate limit is exceeded)
CACHE_VERSION = 1


class NvdError(Exception):
    pass


# ---- state: rate limiter -------------------------------------------------------------------------

@dataclass
class SecurityState:
    """Per-server state kept on Deps.security: request times in the current NVD window."""
    sent_ms: list[int] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def state(deps: Deps) -> SecurityState:
    if deps.security is None:
        deps.security = SecurityState()
    return deps.security


async def _throttle(deps: Deps) -> None:
    """Wait until one more NVD request fits in the rolling 30 s window (5 without key, 50 with)."""
    st = state(deps)
    limit = LIMIT_WITH_KEY if deps.settings.nvd_api_key else LIMIT_NO_KEY
    window_ms = int(WINDOW_SEC * 1000)
    async with st.lock:
        while True:
            now = deps.now_ms()
            st.sent_ms = [t for t in st.sent_ms if now - t < window_ms]
            if len(st.sent_ms) < limit:
                st.sent_ms.append(now)
                return
            await deps.sleep((st.sent_ms[0] + window_ms - now) / 1000 + 0.1)


def web(deps: Deps):
    if deps.web is None:
        deps.web = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(120, connect=20),
                                     headers={"User-Agent": "deviceon-mcp"})
    return deps.web


# ---- file cache ----------------------------------------------------------------------------------

def _cache_dir(deps: Deps) -> str:
    return os.path.join(deps.settings.publish_cache_dir, "security")


def _cache_path(deps: Deps, kind: str, key: str) -> str:
    safe = re.sub(r"[^a-z0-9._-]", "_", key.lower())[:60]
    return os.path.join(_cache_dir(deps), kind, f"{safe}-{hashlib.sha1(key.encode()).hexdigest()[:8]}.json")


def _read_cache(deps: Deps, path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    if doc.get("v") != CACHE_VERSION:
        return None
    if deps.now_ms() - int(doc.get("fetched_ms") or 0) >= CACHE_TTL_SEC * 1000:
        return None
    return doc


def _write_cache(path: str, doc: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False)
    os.replace(tmp, path)


# ---- NVD -----------------------------------------------------------------------------------------

def split_criteria(criteria: str) -> list[str]:
    return re.split(r"(?<!\\):", criteria or "")


SEVERITY_ORDER = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "NONE")


def severity_of(score: float | None) -> str | None:
    """CVSS v3/v4 qualitative rating of a base score (used when NVD gives none)."""
    if score is None:
        return None
    return ("CRITICAL" if score >= 9.0 else "HIGH" if score >= 7.0 else "MEDIUM" if score >= 4.0
            else "LOW" if score > 0 else "NONE")


def _cvss(metrics: dict) -> dict | None:
    """Base score of the CVE: CVSS v3.1, then v4.0, v3.0, v2; the NVD's own (Primary) score first."""
    for key, ver in (("cvssMetricV31", "3.1"), ("cvssMetricV40", "4.0"), ("cvssMetricV30", "3.0"),
                     ("cvssMetricV2", "2.0")):
        rows = [m for m in metrics.get(key) or [] if isinstance(m, dict) and isinstance(m.get("cvssData"), dict)]
        if not rows:
            continue
        row = next((m for m in rows if m.get("type") == "Primary"), rows[0])
        data = row["cvssData"]
        score = data.get("baseScore")
        if score is None:
            continue
        sev = str(data.get("baseSeverity") or row.get("baseSeverity") or "").upper() or severity_of(float(score))
        return {"score": float(score), "severity": sev,
                "version": ver, "vector": data.get("vectorString"), "source": row.get("source")}
    return None


def _walk_matches(configs: list) -> list[dict]:
    out = []
    for conf in configs or []:
        for node in (conf or {}).get("nodes") or []:
            for m in (node or {}).get("cpeMatch") or []:
                if isinstance(m, dict):
                    out.append(m)
    return out


def compact_cve(item: dict, vendor: str, product: str) -> dict | None:
    """The fields kept in the cache: id, dates, status, English description, score, and the cpeMatch entries that
    mark this vendor:product vulnerable. None for rejected CVEs or ones without such an entry."""
    cve = item.get("cve") if isinstance(item, dict) else None
    if not isinstance(cve, dict) or not cve.get("id"):
        return None
    if str(cve.get("vulnStatus") or "").lower() == "rejected":
        return None
    matches = []
    for m in _walk_matches(cve.get("configurations")):
        f = split_criteria(m.get("criteria") or "")
        if not m.get("vulnerable") or len(f) < 6 or f[2] != "a":
            continue
        if f[3].lower() != vendor or f[4].lower() != product:
            continue
        keep = {k: m[k] for k in ("versionStartIncluding", "versionStartExcluding", "versionEndIncluding",
                                  "versionEndExcluding") if m.get(k)}
        keep["version"] = f[5]
        if keep not in matches:
            matches.append(keep)
    if not matches:
        return None
    desc = next((d.get("value") for d in cve.get("descriptions") or [] if d.get("lang") == "en"), "") or ""
    return {"id": cve["id"], "published": (cve.get("published") or "")[:10], "status": cve.get("vulnStatus"),
            "summary": desc[:400], "cvss": _cvss(cve.get("metrics") or {}), "matches": matches}


async def _nvd_page(deps: Deps, match: str, start: int) -> dict:
    headers = {"apiKey": deps.settings.nvd_api_key} if deps.settings.nvd_api_key else {}
    params = {"virtualMatchString": match, "resultsPerPage": PAGE_SIZE, "startIndex": start}
    last = ""
    for attempt in range(RETRIES + 1):
        await _throttle(deps)
        try:
            resp = await web(deps).get(NVD_URL, params=params, headers=headers)
        except httpx.HTTPError as ex:
            last = f"{type(ex).__name__}: {ex}"
        else:
            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError:
                    last = "the answer is not JSON"
            elif resp.status_code == 404:
                return {"totalResults": 0, "vulnerabilities": []}
            elif resp.status_code in (403, 429) or resp.status_code >= 500:
                last = f"HTTP {resp.status_code} (rate limited or busy)"
            else:
                raise NvdError(f"NVD answered HTTP {resp.status_code}: {resp.text[:200]}")
        if attempt < RETRIES:
            await deps.sleep(6 * (attempt + 1))
    raise NvdError(f"NVD did not answer after {RETRIES + 1} tries: {last}")


async def product_cves(deps: Deps, vendor: str, product: str, refresh: bool = False) -> tuple[list[dict], dict]:
    """(compacted CVEs of cpe:2.3:a:vendor:product, info {cached, fetched_ms, total}) from cache or NVD."""
    match = f"cpe:2.3:a:{vendor}:{product}"
    path = _cache_path(deps, "nvd", f"{vendor}_{product}")
    doc = None if refresh else _read_cache(deps, path)
    if doc is not None:
        return doc["cves"], {"cached": True, "fetched_ms": doc["fetched_ms"], "total": len(doc["cves"])}
    cves: list[dict] = []
    start, total = 0, None
    for _ in range(MAX_PAGES):
        page = await _nvd_page(deps, match, start)
        rows = page.get("vulnerabilities") or []
        total = int(page.get("totalResults") or 0)
        for item in rows:
            c = compact_cve(item, vendor, product)
            if c is not None:
                cves.append(c)
        start += len(rows)
        if not rows or start >= total:
            break
    doc = {"v": CACHE_VERSION, "cpe": match, "fetched_ms": deps.now_ms(), "nvd_total": total, "cves": cves}
    try:
        _write_cache(path, doc)
    except OSError as ex:
        log.warning("cannot write the NVD cache %s: %s", path, ex)
    return cves, {"cached": False, "fetched_ms": doc["fetched_ms"], "total": len(cves)}


# ---- KEV -----------------------------------------------------------------------------------------

async def kev_catalog(deps: Deps, refresh: bool = False) -> tuple[dict[str, dict], dict]:
    """({cve id: {date_added, due_date, ransomware, action}}, info) from cache or CISA."""
    path = os.path.join(_cache_dir(deps), "kev.json")
    doc = None if refresh else _read_cache(deps, path)
    if doc is None:
        try:
            resp = await web(deps).get(KEV_URL)
        except httpx.HTTPError as ex:
            raise NvdError(f"cannot download the CISA KEV catalog: {ex}") from ex
        if resp.status_code != 200:
            raise NvdError(f"cannot download the CISA KEV catalog: HTTP {resp.status_code}")
        try:
            raw = resp.json()
        except ValueError as ex:
            raise NvdError("the CISA KEV catalog is not JSON") from ex
        items = {}
        for v in raw.get("vulnerabilities") or []:
            if isinstance(v, dict) and v.get("cveID"):
                items[v["cveID"]] = {"date_added": v.get("dateAdded"), "due_date": v.get("dueDate"),
                                     "ransomware": v.get("knownRansomwareCampaignUse"),
                                     "action": (v.get("requiredAction") or "")[:200]}
        doc = {"v": CACHE_VERSION, "fetched_ms": deps.now_ms(), "catalog_version": raw.get("catalogVersion"),
               "items": items}
        try:
            _write_cache(path, doc)
        except OSError as ex:
            log.warning("cannot write the KEV cache %s: %s", path, ex)
        cached = False
    else:
        cached = True
    return doc["items"], {"cached": cached, "fetched_ms": doc["fetched_ms"],
                          "catalog_version": doc.get("catalog_version"), "count": len(doc["items"])}


# ---- version matching ----------------------------------------------------------------------------

def vparts(v: Any) -> tuple[int, ...] | None:
    """Numeric parts of a version ('24.08' -> (24, 8), 'v1.2.3-beta' -> (1, 2, 3)); None without digits."""
    nums = re.findall(r"\d+", str(v or ""))
    return tuple(int(n) for n in nums) if nums else None


def vcmp(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    """Compare with missing parts as 0, so '24.08' == '24.8.0' (DeviceOn pads versions to 3 parts)."""
    n = max(len(a), len(b))
    a2, b2 = a + (0,) * (n - len(a)), b + (0,) * (n - len(b))
    return (a2 > b2) - (a2 < b2)


def match_affects(version: tuple[int, ...], m: dict) -> bool:
    exact = m.get("version") or "*"
    if exact not in ("*", "-"):
        ev = vparts(exact.replace("\\", ""))
        return ev is not None and vcmp(version, ev) == 0
    if exact == "-":
        return False      # 'not applicable': the CPE has no version, so no version can be matched to it
    for key, ok in (("versionStartIncluding", lambda c: c >= 0), ("versionStartExcluding", lambda c: c > 0),
                    ("versionEndIncluding", lambda c: c <= 0), ("versionEndExcluding", lambda c: c < 0)):
        bound = m.get(key)
        if bound:
            bv = vparts(bound)
            if bv is None or not ok(vcmp(version, bv)):
                return False
    return True     # inside every bound given ('*' with no bound = every version)


def affects(version: str, cve: dict) -> tuple[bool, str | None]:
    """(does the CVE affect this version, fixed version). The fixed version is the highest versionEndExcluding of
    the matching ranges, or None when NVD names none (versionEndIncluding, exact versions, open ranges)."""
    v = vparts(version)
    if v is None:
        return False, None
    hits = [m for m in cve.get("matches") or [] if match_affects(v, m)]
    if not hits:
        return False, None
    ends = [m.get("versionEndExcluding") for m in hits]
    if all(ends):
        return True, max(ends, key=lambda e: vparts(e) or ())
    return True, None
