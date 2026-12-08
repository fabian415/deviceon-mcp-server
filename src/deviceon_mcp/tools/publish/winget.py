"""winget community repository as the source of installers and App Store metadata.

Everything comes from Microsoft's winget CDN (the same data `winget` itself uses), never from GitHub:

- index:   https://cdn.winget.microsoft.com/cache/source2.msix -> Public/index.db (SQLite, ~10 MB), table
           packages(id, name, moniker, latest_version, hash). Cached for a day.
- versions: cache/packages/<id>/<hash[:8]>/versionData.mszyml (MSZIP-compressed YAML: vD[] = {v, rP, s256H});
           its SHA-256 must equal packages.hash.
- manifest: cache/<rP> = merged manifest (YAML, sometimes MSZIP); its SHA-256 must equal s256H. It holds
           InstallerUrl + InstallerSha256, InstallerType, switches, ProductCode, Publisher, descriptions, Tags,
           License, ReleaseNotes and Icons (with IconSha256).

So every byte that ends up in a DeviceOn package is pinned by a hash chain that starts at the index.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import sqlite3
import struct
import time
import zipfile
import zlib
from typing import Any

import yaml
from mcp.server.fastmcp.exceptions import ToolError

CDN = "https://cdn.winget.microsoft.com/cache"
INDEX_URL = f"{CDN}/source2.msix"
INDEX_TTL_SEC = 24 * 3600

_MSZIP_MAGIC = b"\x0a\x51\xe5\xc0\x18\x00"
_index_lock = asyncio.Lock()

# Installer-level fields a merged manifest may put at the root as defaults for every installer.
_INSTALLER_KEYS = {
    "InstallerLocale", "Platform", "MinimumOSVersion", "InstallerType", "NestedInstallerType",
    "NestedInstallerFiles", "Scope", "InstallModes", "InstallerSwitches", "InstallerSuccessCodes",
    "ExpectedReturnCodes", "UpgradeBehavior", "Commands", "Protocols", "FileExtensions", "Dependencies",
    "PackageFamilyName", "ProductCode", "Capabilities", "RestrictedCapabilities", "Markets",
    "InstallerAbortsTerminal", "ReleaseDate", "InstallLocationRequired", "RequireExplicitUpgrade",
    "DisplayInstallWarnings", "UnsupportedOSArchitectures", "UnsupportedArguments", "AppsAndFeaturesEntries",
    "ElevationRequirement", "InstallationMetadata", "DownloadCommandProhibited", "RepairBehavior",
    "ArchiveBinariesDependOnPath", "Authentication",
}


def unmszip(data: bytes) -> bytes:
    """Decode the Windows Compression API MSZIP buffer format winget's CDN uses (.mszyml).

    Layout: 6-byte magic, 2 bytes, u64 total size, then blocks of (u64 uncompressed size, u32 compressed size,
    'CK' + raw deflate). Each block may refer back into the previous 32 KB of output.
    """
    if not data.startswith(_MSZIP_MAGIC):
        raise ValueError("not an MSZIP buffer")
    total = struct.unpack_from("<Q", data, 8)[0]
    pos, out = 16, bytearray()
    while len(out) < total:
        if pos + 12 > len(data):
            raise ValueError("truncated MSZIP buffer")
        clen = struct.unpack_from("<I", data, pos + 8)[0]
        pos += 12
        block = data[pos:pos + clen]
        pos += clen
        if block[:2] != b"CK":
            raise ValueError("bad MSZIP block")
        d = zlib.decompressobj(-15, zdict=bytes(out[-32768:])) if out else zlib.decompressobj(-15)
        out += d.decompress(block[2:]) + d.flush()
    return bytes(out[:total])


class _VersionSafeLoader(yaml.SafeLoader):
    """SafeLoader that never turns a version-looking scalar into a number.

    winget writes versions unquoted, and YAML 1.1 reads `25.00` as the float 25.0, `1.10` as 1.1 and `010` as
    the octal 8, so version '25.00' (7-Zip) could not be found and versions sorted wrong. Floats keep their
    source text; ints stay ints only when written as plain decimal (InstallerSuccessCodes etc.).
    """


def _float_as_text(loader: yaml.SafeLoader, node: yaml.ScalarNode) -> str:
    return loader.construct_scalar(node)


def _int_or_text(loader: yaml.SafeLoader, node: yaml.ScalarNode) -> int | str:
    text = loader.construct_scalar(node)
    return int(text) if re.fullmatch(r"-?(0|[1-9][0-9]*)", text) else text


_VersionSafeLoader.add_constructor("tag:yaml.org,2002:float", _float_as_text)
_VersionSafeLoader.add_constructor("tag:yaml.org,2002:int", _int_or_text)


def load_yaml(text: str | bytes) -> Any:
    return yaml.load(text, Loader=_VersionSafeLoader)  # noqa: S506 - a SafeLoader subclass


def _sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def version_key(v: Any) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", str(v or "")))


async def _get(web, url: str, what: str) -> bytes:
    try:
        resp = await web.get(url)
    except Exception as ex:  # httpx.HTTPError and transport errors
        raise ToolError(f"cannot download the {what} ({url}): {ex}") from ex
    if resp.status_code != 200:
        raise ToolError(f"cannot download the {what}: HTTP {resp.status_code} from {url}")
    return resp.content


class Winget:
    def __init__(self, web, cache_dir: str):
        self.web = web
        self.dir = os.path.join(cache_dir, "winget")
        self.db_path = os.path.join(self.dir, "index.db")

    # ---- index ---------------------------------------------------------------------------------

    async def _ensure_index(self) -> None:
        async with _index_lock:
            try:
                fresh = time.time() - os.path.getmtime(self.db_path) < INDEX_TTL_SEC
            except OSError:
                fresh = False
            if fresh:
                return
            raw = await _get(self.web, INDEX_URL, "winget index")
            os.makedirs(self.dir, exist_ok=True)
            tmp = self.db_path + ".tmp"
            try:
                import io
                with zipfile.ZipFile(io.BytesIO(raw)) as z, open(tmp, "wb") as f:
                    f.write(z.read("Public/index.db"))
                os.replace(tmp, self.db_path)
            except (zipfile.BadZipFile, KeyError) as ex:
                raise ToolError(f"the winget index from {INDEX_URL} is not readable: {ex}") from ex

    def _query(self, sql: str, args: tuple) -> list[tuple]:
        con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()

    async def search(self, query: str, limit: int = 10) -> list[dict]:
        await self._ensure_index()
        q = query.strip().lower()
        if not q:
            return []
        like = f"%{q.replace('%', '').replace('_', '')}%"
        rows = await asyncio.to_thread(
            self._query,
            "SELECT id, name, moniker, latest_version FROM packages "
            "WHERE lower(id) LIKE ? OR lower(name) LIKE ? OR lower(ifnull(moniker,'')) LIKE ? LIMIT 500",
            (like, like, like))

        def rank(r: tuple) -> tuple:
            pid, name, moniker = (str(x or "").lower() for x in r[:3])
            exact = q in (pid, name, moniker) or pid.endswith("." + q)
            prefix = name.startswith(q) or pid.split(".")[-1].startswith(q)
            return (0 if exact else 1 if prefix else 2, len(name))

        rows.sort(key=rank)
        return [{"winget_id": r[0], "name": r[1], "moniker": r[2], "latest_version": r[3]} for r in rows[:limit]]

    async def _package_row(self, winget_id: str) -> tuple:
        await self._ensure_index()
        rows = await asyncio.to_thread(
            self._query, "SELECT id, name, latest_version, hex(hash) FROM packages WHERE lower(id) = ?",
            (winget_id.strip().lower(),))
        if not rows:
            raise ToolError(f"'{winget_id}' is not in the winget repository; use search_app_source to find the id.")
        return rows[0]

    # ---- versions and manifest -----------------------------------------------------------------

    async def versions(self, winget_id: str) -> tuple[str, list[dict]]:
        pid, _name, _latest, hash_hex = await self._package_row(winget_id)
        hash_hex = (hash_hex or "").lower()
        url = f"{CDN}/packages/{pid}/{hash_hex[:8]}/versionData.mszyml"
        raw = await _get(self.web, url, "winget version list")
        if _sha256(raw) != hash_hex:
            raise ToolError(f"the winget version list of {pid} does not match the index hash; refusing to use it.")
        data = load_yaml(unmszip(raw)) or {}
        items = [v for v in data.get("vD") or [] if isinstance(v, dict) and v.get("v") and v.get("rP")]
        items.sort(key=lambda v: version_key(v["v"]), reverse=True)
        return pid, items

    async def manifest(self, winget_id: str, version: str | None = None) -> dict:
        pid, items = await self.versions(winget_id)
        if not items:
            raise ToolError(f"winget lists no versions of {pid}.")
        if version:
            entry = next((v for v in items if str(v["v"]) == version.strip()), None)
            if entry is None:
                raise ToolError(f"{pid} has no version {version} in winget. Available: "
                                + ", ".join(str(v["v"]) for v in items[:15]) + ".")
        else:
            entry = items[0]
        raw = await _get(self.web, f"{CDN}/{entry['rP']}", "winget manifest")
        if _sha256(raw).lower() != str(entry.get("s256H") or "").lower():
            raise ToolError(f"the winget manifest of {pid} {entry['v']} does not match its hash; refusing to use it.")
        if raw.startswith(_MSZIP_MAGIC):
            raw = unmszip(raw)
        doc = load_yaml(raw.decode("utf-8-sig")) or {}
        if not isinstance(doc, dict):
            raise ToolError(f"the winget manifest of {pid} is not readable.")
        doc["Installers"] = merged_installers(doc)
        doc.setdefault("PackageIdentifier", pid)
        doc["PackageVersion"] = str(doc.get("PackageVersion") or entry["v"])
        doc["_versions"] = [str(v["v"]) for v in items[:15]]
        return doc


def merged_installers(doc: dict) -> list[dict]:
    """Installers with the root-level installer defaults applied (InstallerSwitches merged per key)."""
    root = {k: v for k, v in doc.items() if k in _INSTALLER_KEYS}
    out = []
    for inst in doc.get("Installers") or []:
        if not isinstance(inst, dict):
            continue
        merged = {**root, **inst}
        if isinstance(root.get("InstallerSwitches"), dict) or isinstance(inst.get("InstallerSwitches"), dict):
            merged["InstallerSwitches"] = {**(root.get("InstallerSwitches") or {}),
                                           **(inst.get("InstallerSwitches") or {})}
        out.append(merged)
    return out
