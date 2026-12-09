"""Publish a third-party Windows app to the DeviceOn App Store from the winget repository.

Same result as the Portal's App management > Add App wizard (AddNewApp.vue), done server-side:
1. search_app_source / get_app_source: find the app in winget (installer URL + SHA-256, metadata, icon).
2. list_publish_options: the Portal's choices (repositories, operating systems, categories, companies, contacts).
3. request_publish_app: download the installer and check it against the manifest's SHA-256 (and its Authenticode
   signature on Windows), generate install/uninstall scripts, build the package zip, and return a summary with
   the scripts for the user to approve. Nothing is sent to DeviceOn.
4. confirm_action: POST /packagecontrol/package (upload), follow byname/package/uploadstatus until the server
   has parsed and stored it, then POST /packagecontrol/package/detail (App Store entry: title, description,
   company, contact, categories, keywords, icon).

Phase 1 limits: Windows installers only, one operating system per app, new apps only (a groupType that already
exists is refused: new versions go through the Portal's 'Add New Version'). Never auto-confirmed.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import re
import shutil
from datetime import datetime
from typing import Any

import httpx
from mcp.server.fastmcp.exceptions import ToolError

from ...actions import issue_action
from ...client import DeviceOnError
from ...deps import Deps
from . import icon as icons
from . import linux, package, scripts, targets
from .winget import Winget, version_key

log = logging.getLogger("deviceon_mcp.publish")

ACTION = "publish_app"
KIND = "APP"  # the Portal's only app type in Add App (platformData[0].value)

WARNING = ("PUBLISHES THIRD-PARTY SOFTWARE to the DeviceOn App Store: once uploaded, anyone allowed to install apps "
           "can push this installer to devices, where it runs with system rights. Check the source, the scripts "
           "and the license before saying yes.")

_REDISTRIBUTION_RISK = re.compile(r"proprietary|freeware|commercial|shareware|eula|trial|all rights reserved", re.I)


# ---- helpers ------------------------------------------------------------------------------------

def _web(deps: Deps):
    if deps.web is None:
        deps.web = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(120, connect=20),
                                     headers={"User-Agent": "deviceon-mcp"})
    return deps.web


def _winget(deps: Deps) -> Winget:
    return Winget(_web(deps), deps.settings.publish_cache_dir)


def _text(v: Any, limit: int = 4000) -> str:
    return str(v or "").strip()[:limit]


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text or ""))).strip()


def to_html(text: str) -> str:
    """Plain text -> <p> paragraphs (blank lines) with <br> line breaks; HTML is kept as given."""
    text = (text or "").strip()
    if re.search(r"<(p|br|ul|ol|li|b|i|u|strong|em|a)\b", text, re.I):
        return text
    paras = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    return "".join("<p>" + html.escape(p.strip()).replace("\n", "<br>") + "</p>" for p in paras)


def short_description(text: str) -> str:
    """The Portal's description_short: the first ~40 characters of the plain text, cut at a word if it has spaces."""
    plain = _plain(text)
    if len(plain) <= 40:
        return plain
    if " " not in plain[:41]:
        return plain[:40]
    out = ""
    for word in plain.split(" "):
        out = f"{out} {word}" if out else word
        if len(out) > 40:
            return out[:40]
    return out


def match_os_tags(tags: list[dict], arch: str) -> list[dict]:
    """DeviceOn OS tags that mean Windows on this architecture (title arch first: 'win,x64,x86' is Windows x64)."""
    return [t for t in tags if t.get("tag") and targets.tag_os(t) == "windows" and targets.tag_arch(t) == arch]


def _tag_item(t: dict) -> dict:
    return {"tag": t.get("tag"), "title": t.get("title"), "devices": len(t.get("deviceInfos") or [])}


def _installer_item(inst: dict) -> dict:
    item = {"architecture": inst.get("Architecture"), "type": scripts.installer_type(inst),
            "scope": inst.get("Scope"), "url": inst.get("InstallerUrl")}
    reason = scripts.unsupported_reason(inst)
    item["publishable"] = reason is None
    if reason:
        item["why_not"] = reason
    return {k: v for k, v in item.items() if v not in (None, "")}


def pick_installer(installers: list[dict], arch: str, installer_type: str | None) -> dict:
    fits = [i for i in installers
            if str(i.get("Architecture") or "").lower() in (arch, "neutral")
            and (not installer_type or scripts.installer_type(i) == installer_type.lower())]
    usable = [i for i in fits if scripts.unsupported_reason(i) is None]
    if not usable:
        seen = ", ".join(sorted({f"{i.get('Architecture')}/{scripts.installer_type(i)}" for i in installers})) or "none"
        why = "; ".join(sorted({scripts.unsupported_reason(i) or "" for i in fits} - {""}))
        raise ToolError(f"no publishable installer for architecture '{arch}'"
                        + (f" and type '{installer_type}'" if installer_type else "")
                        + f". Installers in winget: {seen}." + (f" ({why})" if why else ""))
    usable.sort(key=lambda i: (str(i.get("Scope") or "machine").lower() == "user",
                               str(i.get("Architecture") or "").lower() == "neutral",
                               scripts.TYPE_ORDER[scripts.installer_type(i)]))
    return usable[0]


def _flat_categories(cats: list[dict]) -> list[dict]:
    out = []
    for c in cats:
        out.append(c)
        out.extend(x for x in c.get("list") or [] if isinstance(x, dict))
    return [c for c in out if c.get("category")]


def _company_by_name(companies: list[dict], name: str) -> dict | None:
    n = (name or "").strip().lower()
    return next((c for c in companies if str(c.get("name") or "").strip().lower() == n), None) if n else None


async def _call(what: str, coro):
    try:
        return await coro
    except DeviceOnError as ex:
        raise ToolError(f"cannot read {what}: {ex}") from ex


# ---- installer download and checks --------------------------------------------------------------

async def download_installer(deps: Deps, url: str, sha256: str | None, file_name: str) -> str:
    """Download into <cache>/installers/<sha256>/<file_name> (reused when already there) and check the SHA-256.
    Without sha256 (a Linux download whose publisher gives none) the file is kept under its computed hash and the
    caller reports it as unverified."""
    sha = (sha256 or "").lower() or None
    root = os.path.join(deps.settings.publish_cache_dir, "installers")
    if sha:
        path = os.path.join(root, sha, file_name)
        if os.path.isfile(path) and _sha256_file(path) == sha:
            return path
    if not url.lower().startswith("https://"):
        raise ToolError(f"refusing to download over a non-HTTPS URL: {url}")
    os.makedirs(root, exist_ok=True)
    limit = deps.settings.publish_max_download_mb * 1024 * 1024
    tmp = os.path.join(root, f".{file_name}.{os.getpid()}.part")
    h = hashlib.sha256()
    size = 0
    try:
        async with _web(deps).stream("GET", url, timeout=httpx.Timeout(deps.settings.upload_timeout_sec,
                                                                       connect=30)) as resp:
            if resp.status_code != 200:
                raise ToolError(f"download failed: HTTP {resp.status_code} from {url}")
            with open(tmp, "wb") as f:
                async for chunk in resp.aiter_bytes(1 << 20):
                    size += len(chunk)
                    if size > limit:
                        raise ToolError(f"the download is larger than {deps.settings.publish_max_download_mb} MB "
                                        "(DEVICEON_PUBLISH_MAX_DOWNLOAD_MB).")
                    h.update(chunk)
                    f.write(chunk)
    except httpx.HTTPError as ex:
        _remove(tmp)
        raise ToolError(f"download failed ({url}): {ex}") from ex
    except ToolError:
        _remove(tmp)
        raise
    got = h.hexdigest()
    if sha and got != sha:
        _remove(tmp)
        raise ToolError(f"the downloaded file does not match the expected SHA-256 (expected {sha}, got {got}); "
                        "refusing to publish it.")
    path = os.path.join(root, got, file_name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    os.replace(tmp, path)
    return path


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


_SIG_SCRIPT = ("$s = Get-AuthenticodeSignature -LiteralPath $env:DEVICEON_SIG_PATH; "
               "$o = @{status = [string]$s.Status; signer = ''}; "
               "if ($s.SignerCertificate) { $o.signer = $s.SignerCertificate.Subject }; "
               "$o | ConvertTo-Json -Compress")


async def authenticode(path: str) -> dict | None:
    """Authenticode status of a file ({status: Valid/NotSigned/HashMismatch..., signer}); None off Windows."""
    if os.name != "nt":
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _SIG_SCRIPT,
            env={**os.environ, "DEVICEON_SIG_PATH": path},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, _err = await asyncio.wait_for(proc.communicate(), 60)
        return json.loads(out.decode("utf-8", "replace").strip() or "{}") or None
    except Exception as ex:  # no PowerShell, timeout, unexpected output: report "unknown"
        log.info("authenticode check failed: %s", ex)
        return None


# ---- read-only tools ----------------------------------------------------------------------------

async def search_app_source(deps: Deps, query: str, limit: int = 10) -> dict:
    if not (query or "").strip():
        raise ToolError("query is required, e.g. the app name the user gave.")
    found = await _winget(deps).search(query, max(1, min(limit, 30)))
    notes = ["Source: the winget community repository (Microsoft's CDN)."]
    if found:
        notes.append("Pick the right winget_id (ask the user if several fit), then call get_app_source(winget_id).")
    else:
        notes.append("Nothing found: try another spelling or the vendor name.")
    return {"query": query, "results": found, "notes": notes}


async def get_app_source(deps: Deps, winget_id: str, version: str | None = None) -> dict:
    m = await _winget(deps).manifest(winget_id, version)
    installers = m.get("Installers") or []
    archs = sorted({str(i.get("Architecture") or "").lower() for i in installers} - {""})
    name = _text(m.get("PackageName"), 200)
    try:
        app_id = package.group_type_from_name(name)
        app_id_free = await deps.client.publish_type_valid(app_id)
    except (ToolError, DeviceOnError):
        app_id, app_id_free = None, None
    try:
        dv = package.normalize_version(m["PackageVersion"])
        version_note = None
    except ToolError as ex:
        dv, version_note = None, str(ex)
    try:
        tags = await deps.client.publish_os_tags()
    except DeviceOnError:
        tags = []
    lang = deps.settings.publish_language
    out = {
        "winget_id": m.get("PackageIdentifier"),
        "name": name,
        "version": m["PackageVersion"],
        "deviceon_version": dv,
        "other_versions": [v for v in m.get("_versions", []) if v != m["PackageVersion"]][:10],
        "publisher": _text(m.get("Publisher"), 200),
        "publisher_url": m.get("PublisherUrl"),
        "homepage": m.get("PackageUrl"),
        "license": _text(m.get("License"), 200),
        "license_url": m.get("LicenseUrl"),
        "short_description": _text(m.get("ShortDescription"), 500),
        "description": _text(m.get("Description")),
        "tags": [str(t) for t in m.get("Tags") or []][:20],
        "release_notes": _text(m.get("ReleaseNotes")),
        "release_notes_url": m.get("ReleaseNotesUrl"),
        "has_icon": bool(m.get("Icons")),
        "installers": [_installer_item(i) for i in installers],
        "suggested": {
            "app_name": name,
            "app_id": app_id,
            "app_id_free": app_id_free,
            "deviceon_os_tags": {a: [_tag_item(t) for t in match_os_tags(tags, a)] for a in archs if a != "neutral"},
        },
        "notes": [
            f"Write the App Store description in {lang} (a few short paragraphs: what it is, main features), based on "
            "description/short_description; and a short changelog in the same language from release_notes "
            "(or say where the release notes are). Keywords: up to 10, from tags.",
            "Pick 1-3 categories and a repository with list_publish_options, then call request_publish_app.",
        ],
    }
    if version_note:
        out["notes"].insert(0, version_note)
    if app_id_free is False:
        out["notes"].insert(0, f"App id '{app_id}' is already used in DeviceOn: pass another app_name, or add a "
                               "new version in the Portal (new versions are not supported here yet).")
    return {k: v for k, v in out.items() if v not in (None, "", [])}


async def list_publish_options(deps: Deps) -> dict:
    storages = await _call("the repositories", deps.client.publish_storages())
    tags = await _call("the operating systems", deps.client.publish_os_tags())
    cats = await _call("the categories", deps.client.publish_categories())
    companies = await _call("the companies", deps.client.publish_companies())
    contacts = await _call("the support contacts", deps.client.publish_contacts())
    return {
        "repositories": [{"id": s.get("id"), "name": s.get("storageName"), "protocol": s.get("protocol")}
                         for s in storages if not s.get("master")],
        "operating_systems": [_tag_item(t) for t in tags if t.get("tag")],
        "categories": [{"category": c.get("category"), "title": c.get("title"),
                        "description": _text(c.get("description"), 120) or None} for c in _flat_categories(cats)],
        "companies": [{"id": c.get("pcid"), "name": c.get("name"), "website": c.get("website") or None}
                      for c in companies],
        "contacts": [{"id": c.get("cid"), "name": c.get("name"), "mail": c.get("mail")} for c in contacts],
        "notes": ["request_publish_app defaults: the first repository, the operating system matching the installer "
                  "architecture, the company named like the winget Publisher (created if missing), the first "
                  "contact. Master repositories are not listed (uploads to them are refused)."],
    }


# ---- request / execute --------------------------------------------------------------------------

def _pick_storage(storages: list[dict], storage: str | None) -> dict:
    usable = [s for s in storages if not s.get("master") and s.get("id") is not None]
    if not usable:
        raise ToolError("DeviceOn has no repository that accepts uploads (only master storages); add one in the Portal.")
    if not storage:
        return usable[0]
    want = str(storage).strip().lower()
    hit = next((s for s in usable if str(s.get("id")) == want or str(s.get("storageName") or "").lower() == want), None)
    if hit is None:
        raise ToolError(f"repository '{storage}' not found. Available: "
                        + ", ".join(f"{s.get('storageName')} (id {s.get('id')})" for s in usable) + ".")
    return hit


def _pick_categories(cats: list[dict], wanted: list[str]) -> list[str]:
    flat = _flat_categories(cats)
    if not wanted:
        raise ToolError("categories are required (1-3), from list_publish_options.")
    if len(wanted) > 3:
        raise ToolError("at most 3 categories.")
    out = []
    for w in wanted:
        k = str(w).strip().lower()
        hit = next((c for c in flat if str(c["category"]).lower() == k or str(c.get("title") or "").lower() == k), None)
        if hit is None:
            raise ToolError(f"category '{w}' not found. Available: "
                            + ", ".join(f"{c['category']}" for c in flat[:60]) + ".")
        if hit["category"] not in out:
            out.append(hit["category"])
    return out


def _pick_contact(contacts: list[dict], contact: str | None) -> dict | None:
    if not contacts:
        return None
    if not contact:
        return contacts[0]
    k = contact.strip().lower()
    hit = next((c for c in contacts if k in (str(c.get("name") or "").lower(), str(c.get("mail") or "").lower(),
                                            str(c.get("cid")))), None)
    if hit is None:
        raise ToolError(f"support contact '{contact}' not found. Available: "
                        + ", ".join(f"{c.get('name')} <{c.get('mail')}>" for c in contacts) + ".")
    return hit


async def _app_versions(deps: Deps, group_type: str) -> tuple[dict | None, list[dict]]:
    """(storage holding the app's newest version, its versions newest first); (None, []) when the app has no
    package. typeValid is not enough to tell: it only says whether ANOTHER account uses the app id."""
    storages = await _call("the app's repository", deps.client.ota_app_latest_storages(group_type))
    if not storages or storages[0].get("stgId") is None:
        return None, []
    stg = storages[0]
    versions = await _call("the app's versions", deps.client.ota_app_versions(stg["stgId"], group_type))
    versions = sorted((v for v in versions if v.get("version")), key=lambda v: version_key(v["version"]), reverse=True)
    return stg, versions


def _wanted_targets(target_list: list[str] | None, os_tag: str | None, architecture: str) -> list[str]:
    if target_list:
        return list(target_list)
    if os_tag:
        return [os_tag]
    return [f"windows-{(architecture or 'x64').strip().lower()}"]


def _linux_file_name(url: str, fallback: str) -> str:
    from urllib.parse import unquote, urlparse

    name = re.sub(r"[^A-Za-z0-9._+-]", "_", unquote(urlparse(url).path.rsplit("/", 1)[-1])).strip("._")
    return (name or fallback)[-120:]


async def _build_targets(deps: Deps, *, m: dict | None, group_type: str, dv: str, title: str,
                         tgts: list[targets.Target], installer_type: str | None, linux_source: dict | None,
                         changelog: str | None, reboot: bool) -> dict:
    """Build one package per target (Windows from the winget manifest, Linux from linux_source); several packages
    become one '-group-' zip. -> {built, packages, texts, sources, warnings, changelog, out_dir, installer_path}."""
    meta = m or {}
    log_text = (changelog or _text(meta.get("ReleaseNotes"))
                or (f"Release notes: {meta['ReleaseNotesUrl']}" if meta.get("ReleaseNotesUrl") else f"{title} {dv}"))
    out_dir = os.path.join(deps.settings.publish_cache_dir, "build", group_type, dv)
    shutil.rmtree(out_dir, ignore_errors=True)
    items_dir = os.path.join(out_dir, "items") if len(tgts) > 1 else out_dir
    warnings = [WARNING]
    built_list, texts, sources = [], {}, []
    first_installer = None
    sig_cache: dict[str, dict | None] = {}

    for t in tgts:
        if t.os == "windows":
            if m is None:
                raise ToolError(f"{t.label} is a Windows target: pass winget_id for the Windows installer.")
            inst = pick_installer(m.get("Installers") or [], t.arch or "x64", installer_type)
            if not inst.get("InstallerUrl") or not inst.get("InstallerSha256"):
                raise ToolError("the winget installer entry has no URL or SHA-256; refusing to publish it.")
            file_name = scripts.safe_file_name(str(inst["InstallerUrl"]), inst, f"{group_type}-{dv}-setup")
            path = await download_installer(deps, str(inst["InstallerUrl"]), str(inst["InstallerSha256"]), file_name)
            first_installer = first_installer or path
            if path not in sig_cache:
                sig_cache[path] = await authenticode(path)
            sig = sig_cache[path]
            if sig is None:
                sig_text = "not checked (only on Windows)"
            else:
                sig_text = f"{sig.get('status')}" + (f", {sig.get('signer')}" if sig.get("signer") else "")
                if str(sig.get("status")) != "Valid":
                    warnings.append(f"{t.title}: the installer's Authenticode signature is {sig.get('status')}.")
            if str(inst.get("Scope") or "").lower() == "user":
                warnings.append(f"{t.title}: per-user installer; the agent runs it as SYSTEM, so it installs for "
                                "that account.")
            scr = scripts.build_scripts(m, inst, file_name, group_type)
            files: dict[str, str | bytes] = {file_name: path}
            files.update({n: scripts.script_bytes(n, c) for n, c in scr.items()})
            deploy, remove = scripts.INSTALL_FILE, scripts.UNINSTALL_FILE
            source = {"installer": f"{inst.get('Architecture')} {scripts.installer_type(inst)}"
                                   + (f", scope {inst.get('Scope')}" if inst.get("Scope") else ""),
                      "url": inst.get("InstallerUrl"), "sha256": str(inst["InstallerSha256"]).lower(),
                      "sha256_check": "matches the winget manifest", "signature": sig_text}
        elif t.os in ("deb", "rpm", "linux", "unknown"):
            src = linux.validate(linux_source)
            method = src["method"]
            if method in ("apt", "deb") and t.os != "deb":
                raise ToolError(f"{t.label} is not Debian/Ubuntu; method '{method}' needs dpkg. Use method 'tar' "
                                "or leave this target out.")
            file_name, path, deb_pkg = None, None, None
            source = {"method": method}
            if method == "apt":
                source["package"] = src["package"] + (f" ={src['apt_version']}" if src.get("apt_version") else "")
                source["note"] = "installed from the device's apt repositories (needs their network access)"
            else:
                url = linux.for_arch(src.get("url"), t.arch)
                if not url:
                    raise ToolError(f"linux_source.url has no URL for {t.arch or 'this'} architecture ({t.label}).")
                sha = linux.for_arch(src.get("sha256"), t.arch)
                file_name = _linux_file_name(str(url), f"{group_type}-{dv}.{'deb' if method == 'deb' else 'tar.gz'}")
                path = await download_installer(deps, str(url), sha, file_name)
                source.update({"url": url, "sha256": _sha256_file(path),
                               "sha256_check": "matches the given SHA-256" if sha else "NOT VERIFIED (no sha256 given)"})
                if not sha:
                    warnings.append(f"{t.title}: {file_name} was downloaded without an expected SHA-256; pass "
                                    "linux_source.sha256 from the publisher to verify it.")
                if method == "deb":
                    ctrl = await asyncio.to_thread(linux.deb_control, path)
                    deb_pkg = src.get("package") or ctrl.get("Package")
                    source["deb"] = {k: ctrl.get(k) for k in ("Package", "Version", "Architecture") if ctrl.get(k)}
                    deb_arch = str(ctrl.get("Architecture") or "")
                    want = {"x64": "amd64", "arm64": "arm64", "x86": "i386"}.get(t.arch or "")
                    if deb_arch and deb_arch != "all" and want and deb_arch != want:
                        raise ToolError(f"{file_name} is for {deb_arch}, but {t.label} is {want}; give the right URL "
                                        "per architecture (linux_source.url = {\"x64\": ..., \"arm64\": ...}).")
            scr = linux.build_scripts(src, f"{title} {dv}", group_type, file_name, deb_pkg)
            files = {file_name: path} if path else {}
            files.update({n: c.encode("utf-8") for n, c in scr.items()})
            deploy, remove = linux.INSTALL_FILE, linux.UNINSTALL_FILE
        else:
            raise ToolError(f"{t.label}: {t.os} targets are not supported (Windows, Debian/Ubuntu, Linux tar).")
        built = await asyncio.to_thread(package.build_package, items_dir, group_type, dv, t.tag, t.title, log_text,
                                        files, deploy, remove, reboot)
        built_list.append(built)
        texts[t.label] = scr
        sources.append({"os": t.label, **source})

    final = built_list[0] if len(built_list) == 1 else \
        await asyncio.to_thread(package.build_group, out_dir, group_type, dv, built_list)
    if reboot:
        warnings.append("reboot=true: devices restart after the install.")
    if m is not None:
        license_text = _text(m.get("License"), 200)
        if not license_text or _REDISTRIBUTION_RISK.search(license_text):
            warnings.append(f"license '{license_text or 'unknown'}': make sure you may redistribute this software "
                            "inside your organisation.")
    if len(tgts) > 1:
        warnings.append(f"{len(tgts)} operating systems in one upload ('-group-' package): "
                        + ", ".join(t.title for t in tgts) + ".")
    return {"built": final, "packages": [b["name"] for b in built_list], "texts": texts, "sources": sources,
            "warnings": warnings, "changelog": log_text, "out_dir": out_dir, "installer_path": first_installer,
            "targets": tgts}


def _source_summary(m: dict | None, b: dict) -> dict:
    head = {"winget_id": m.get("PackageIdentifier"), "winget_version": m.get("PackageVersion"),
            "license": _text(m.get("License"), 200) or None,
            "publisher": _text(m.get("Publisher"), 200) or None} if m else {}
    if len(b["sources"]) == 1:
        return {**head, **{k: v for k, v in b["sources"][0].items() if k != "os"}}
    return {**head, "per_os": b["sources"]}


def _package_summary(b: dict, repo: str) -> dict:
    built = b["built"]
    out = {"file": built["name"], "size_mb": round(built["size"] / 1048576, 1), "repository": repo,
           "local_path": built["path"]}
    if len(b["targets"]) == 1:
        out["operating_system"] = b["targets"][0].label
    else:
        out["operating_systems"] = [t.label for t in b["targets"]]
        out["packages"] = b["packages"]
    return out


def _scripts_summary(b: dict) -> dict:
    return next(iter(b["texts"].values())) if len(b["texts"]) == 1 else b["texts"]


async def request_publish_app(
    deps: Deps,
    winget_id: str | None,
    app_name: str,
    description: str,
    categories: list[str],
    version: str | None = None,
    architecture: str = "x64",
    installer_type: str | None = None,
    os_tag: str | None = None,
    storage: str | None = None,
    keywords: list[str] | None = None,
    changelog: str | None = None,
    company: str | None = None,
    contact: str | None = None,
    share: bool = False,
    reboot: bool = False,
    deviceon_version: str | None = None,
    target_list: list[str] | None = None,
    linux_source: dict | None = None,
    homepage: str | None = None,
) -> dict:
    if not (description or "").strip():
        raise ToolError(f"description is required: the App Store text, written in {deps.settings.publish_language}.")
    group_type = package.group_type_from_name(app_name)
    tags = await _call("the operating systems", deps.client.publish_os_tags())
    tgts = targets.resolve(tags, _wanted_targets(target_list, os_tag, architecture))

    if winget_id:
        m = await _winget(deps).manifest(winget_id, version)
        dv = package.normalize_version(deviceon_version or m["PackageVersion"])
        meta = m
    else:
        if any(t.os == "windows" for t in tgts):
            raise ToolError("Windows targets need winget_id (the Windows installer comes from winget).")
        if not (deviceon_version or version):
            raise ToolError("without winget_id pass the app version (version or deviceon_version).")
        if not company:
            raise ToolError("without winget_id pass company (the provider shown in the App Store).")
        m = None
        dv = package.normalize_version(deviceon_version or version)
        meta = {"PackageName": app_name, "PackageVersion": dv, "Publisher": company, "PackageUrl": homepage or "",
                "Tags": keywords or []}

    if not await _call("the app id check", deps.client.publish_type_valid(group_type)):
        raise ToolError(f"app id '{group_type}' (from app_name '{app_name}') is used by another DeviceOn account; "
                        "use another app_name.")
    existing, _vers = await _app_versions(deps, group_type)
    if existing is not None:
        raise ToolError(f"app '{group_type}' already exists in the App Store (newest version "
                        f"{_vers[0]['version'] if _vers else '?'}). For a new version use request_publish_version; "
                        "to start over, request_delete_app first.")
    storages = await _call("the repositories", deps.client.publish_storages())
    stg = _pick_storage(storages, storage)
    cats = _pick_categories(await _call("the categories", deps.client.publish_categories()), categories)
    companies = await _call("the companies", deps.client.publish_companies())
    contacts = await _call("the support contacts", deps.client.publish_contacts())
    who = _pick_contact(contacts, contact)
    com_name = (company or _text(meta.get("Publisher"), 100)).strip()
    if not com_name:
        raise ToolError("the winget manifest names no publisher; pass company (an existing company or a new name).")
    com = _company_by_name(companies, com_name)

    b = await _build_targets(deps, m=m, group_type=group_type, dv=dv, title=app_name.strip(), tgts=tgts,
                             installer_type=installer_type, linux_source=linux_source, changelog=changelog,
                             reboot=reboot)
    built, log_text = b["built"], b["changelog"]
    icon_png, icon_src = await icons.find_icon(_web(deps), meta, b["installer_path"], app_name)
    icon_path = os.path.join(b["out_dir"], "icon.png")
    with open(icon_path, "wb") as f:
        f.write(icon_png)

    desc_html = to_html(description)
    kw = [str(k).strip() for k in (keywords if keywords is not None else meta.get("Tags") or []) if str(k).strip()][:10]
    fields = {
        "groupType": group_type, "stgId": str(stg["id"]), "version": dv, "kind": KIND,
        "categories": ",".join(cats), "share": "true" if share else "false", "title": app_name.strip(),
        "lastupdate": datetime.now().strftime("%m/%d/%Y"), "description": desc_html,
        "description_short": short_description(desc_html), "keywords": ",".join(kw),
        "contact_id": str(who["cid"]) if who else "", "contact_mail": who.get("mail", "") if who else "",
        "contact_name": who.get("name", "") if who else "",
    }
    if com:
        fields["comId"] = str(com["pcid"])
    else:
        fields.update({"comName": com_name, "website": str(meta.get("PublisherUrl") or meta.get("PackageUrl") or ""),
                       "comDesc": ""})

    warnings = b["warnings"]
    if share:
        warnings.append("share=true: the app is visible to every DeviceOn account, not only yours.")

    summary = {
        "app": {"title": app_name.strip(), "app_id": group_type, "version": dv, "type": "APP (application)",
                "public": share},
        "source": _source_summary(m, b),
        "package": _package_summary(b, f"{stg.get('storageName')} (id {stg['id']})"),
        "store_entry": {
            "description_short": fields["description_short"], "categories": cats, "keywords": kw,
            "company": str(com.get("name")) if com else f"NEW: {com_name}",
            "support_contact": f"{who.get('name')} <{who.get('mail')}>" if who else None,
            "icon": f"{icon_src}, {icons.px(icon_png)} px", "icon_path": icon_path,
            "changelog": _text(log_text, 300),
        },
        "scripts": _scripts_summary(b),
    }
    params = {"stg_id": stg["id"], "zip_path": built["path"], "zip_name": built["name"], "md5": built["md5"],
              "group_type": group_type, "version": dv, "title": app_name.strip(), "fields": fields,
              "icon_path": icon_path}
    return await issue_action(deps, ACTION, params, summary, warnings, auto_ok=False)

_DONE = {"UPLOAD_END", "RECORDDB"}
_OK_CODES = {"SUCCESS", "", "NONE", "UNKNOWN"}


async def _wait_uploaded(deps: Deps, name: str, stg_id: int, owner: int) -> dict:
    deadline = deps.now_ms() + deps.settings.upload_timeout_sec * 1000
    last: dict = {}
    while True:
        try:
            rows = await deps.client.publish_upload_status(name, stg_id, owner)
        except DeviceOnError as ex:
            log.info("upload status failed: %s", ex)
            rows = []
        row = next((r for r in rows if r.get("pkgName") == name), rows[0] if rows else None)
        if row:
            last = row
            code = str(row.get("errorCode") or "").upper()
            status = str(row.get("status") or "").upper()
            if code not in _OK_CODES:
                raise ToolError(f"the server rejected the package {name}: {code}"
                                + (f" ({row.get('errorMessage')})" if row.get("errorMessage") else "")
                                + (f" during {status}" if status else ""))
            if status in _DONE:
                return row
        else:
            try:
                if await deps.client.publish_package_info(name, stg_id):
                    return {"status": "RECORDDB", "errorCode": "SUCCESS"}
            except DeviceOnError:
                pass
        if deps.now_ms() >= deadline:
            raise ToolError(f"the upload of {name} did not finish within {deps.settings.upload_timeout_sec} s "
                            f"(last status: {last.get('status') or 'unknown'}); check App management in the Portal.")
        await deps.sleep(3)


async def _upload_and_wait(deps: Deps, params: dict) -> None:
    """POST the package zip, then follow the server's async parse/upload to UPLOAD_END."""
    try:
        rows = await deps.client.publish_upload_package(params["stg_id"], params["zip_path"],
                                                        deps.settings.upload_timeout_sec)
    except DeviceOnError as ex:
        raise ToolError(f"the upload was refused: {ex}") from ex
    row = rows[0] if rows else {}
    if str(row.get("errorCode") or "").upper() != "SUCCESS":
        raise ToolError(f"the server refused the package: {row.get('errorCode') or 'no answer'}"
                        + (f" ({row.get('oprtRetMsg') or row.get('retMsg')})"
                           if row.get("oprtRetMsg") or row.get("retMsg") else ""))
    owner = int(row.get("pkgOwnerId") or 0)
    await _wait_uploaded(deps, params["zip_name"], params["stg_id"], owner)


async def execute(deps: Deps, params: dict) -> dict:
    package.verify_package(params["zip_path"], params["md5"])
    group_type = params["group_type"]
    if not await _call("the app id check", deps.client.publish_type_valid(group_type)):
        raise ToolError(f"app id '{group_type}' was taken in the meantime; nothing was uploaded.")
    await _upload_and_wait(deps, params)

    with open(params["icon_path"], "rb") as f:
        icon_png = f.read()
    try:
        detail = await deps.client.publish_package_detail(params["fields"], ("icon.png", icon_png, "image/png"))
    except DeviceOnError as ex:
        detail = {"errorCode": "FAILED", "oprtRetMsg": str(ex)}
    detail_ok = str(detail.get("errorCode") or "").upper() == "SUCCESS"
    out = {
        "status": "published" if detail_ok else "uploaded_without_store_entry",
        "app_id": group_type, "version": params["version"], "package": params["zip_name"],
        "repository_id": params["stg_id"],
    }
    if detail_ok:
        out["next"] = (f"'{params['title']}' {params['version']} is in the App Store. Offer a trial install: "
                       f"list_trial_devices(app='{group_type}'), ask the user which device is the test machine (the "
                       "trial installs, checks and then cleanly uninstalls), then request_trial_install.")
    else:
        out["store_entry_error"] = detail.get("oprtRetMsg") or detail.get("errorCode")
        out["next"] = ("The package is uploaded but its App Store entry (description, icon, company) was not saved; "
                       "fill it in with the Portal's 'Edit App Information'.")
    return out


# ---- icon of an app already in the App Store ------------------------------------------------------

ICON_ACTION = "update_app_icon"


async def _app_detail(deps: Deps, app: str) -> dict:
    try:
        return await deps.client.publish_app_detail(app.strip())
    except DeviceOnError as ex:
        raise ToolError(f"app '{app}' not found in the App Store (pass its app id, e.g. 'PuTTY'): {ex}") from ex


async def request_update_app_icon(deps: Deps, app: str, winget_id: str | None = None,
                                  image_url: str | None = None) -> dict:
    """Find an icon (from image_url, or the winget app: manifest icon, installer, website) and prepare replacing the
    icon of an existing App Store app. The PATCH rewrites the whole entry, so the current values are read here and
    sent back unchanged."""
    if not (winget_id or image_url):
        raise ToolError("pass winget_id (the app's winget id, see search_app_source) or image_url.")
    detail = await _app_detail(deps, app)
    group_type = str(detail.get("groupType") or app)
    storages = await _call("the app's repository", deps.client.ota_app_latest_storages(group_type))
    if not storages or storages[0].get("stgId") is None:
        raise ToolError(f"no repository holds '{group_type}'.")
    stg_id = storages[0]["stgId"]

    if image_url:
        if not image_url.lower().startswith(("https://", "http://")):
            raise ToolError("image_url must be an http(s) URL.")
        try:
            resp = await _web(deps).get(image_url, timeout=30)
        except httpx.HTTPError as ex:
            raise ToolError(f"cannot download {image_url}: {ex}") from ex
        png = icons.to_png(resp.content) if resp.status_code == 200 and len(resp.content) < 5 * 1024 * 1024 else None
        if not png:
            raise ToolError(f"{image_url} is not a readable image (HTTP {resp.status_code}).")
        png, source = icons.upscale(png), f"image_url ({image_url})"
    else:
        m = await _winget(deps).manifest(winget_id)
        installer_path = None
        if not m.get("Icons"):
            try:
                inst = pick_installer(m.get("Installers") or [], "x64", None)
            except ToolError:
                inst = next((i for i in m.get("Installers") or [] if i.get("InstallerUrl")), None)
            if inst and inst.get("InstallerUrl") and inst.get("InstallerSha256"):
                name = scripts.safe_file_name(str(inst["InstallerUrl"]), inst, f"{group_type}-setup")
                try:
                    installer_path = await download_installer(deps, str(inst["InstallerUrl"]),
                                                              str(inst["InstallerSha256"]), name)
                except ToolError as ex:
                    log.info("installer for icon not available: %s", ex)
        png, source = await icons.find_icon(_web(deps), m, installer_path, str(detail.get("title") or group_type))
        if source.startswith("placeholder"):
            raise ToolError(f"no icon found for {winget_id} (winget manifest, installer, website); pass image_url.")

    out_dir = os.path.join(deps.settings.publish_cache_dir, "icons")
    os.makedirs(out_dir, exist_ok=True)
    icon_path = os.path.join(out_dir, f"{group_type}.png")
    with open(icon_path, "wb") as f:
        f.write(png)
    summary = {"app": f"{detail.get('title') or group_type} ({group_type})", "icon_source": source,
               "icon_size_px": icons.px(png), "icon_path": icon_path, "repository_id": stg_id,
               "keeps": "title, description, categories, keywords, company, support contact, screenshots"}
    params = {"group_type": group_type, "stg_id": stg_id, "icon_path": icon_path}
    return await issue_action(deps, ICON_ACTION, params, summary,
                              ["Replaces the app's icon in the App Store (the other fields are sent back unchanged)."])


async def execute_update_icon(deps: Deps, params: dict) -> dict:
    # PATCH package/detail is a partial update (PackageDetailBean.updatePackageDetail(.., skipNull=true)): fields
    # not in the form stay as they are, so only the icon is sent.
    with open(params["icon_path"], "rb") as f:
        png = f.read()
    try:
        res = await deps.client.publish_update_detail(params["stg_id"], params["group_type"], {},
                                                      ("icon.png", png, "image/png"))
    except DeviceOnError as ex:
        raise ToolError(f"the server refused the update: {ex}") from ex
    if str(res.get("errorCode") or "").upper() != "SUCCESS":
        raise ToolError(f"the server refused the update: {res.get('oprtRetMsg') or res.get('errorCode')}")
    return {"status": "icon_updated", "app_id": params["group_type"]}


# ---- new version of an app already in the App Store ------------------------------------------------

VERSION_ACTION = "publish_version"


async def request_publish_version(
    deps: Deps,
    app: str,
    winget_id: str | None,
    version: str | None = None,
    changelog: str | None = None,
    architecture: str = "x64",
    installer_type: str | None = None,
    os_tag: str | None = None,
    deviceon_version: str | None = None,
    reboot: bool = False,
    target_list: list[str] | None = None,
    linux_source: dict | None = None,
) -> dict:
    """Like the Portal's 'Add New Version': build the new version under the existing app id, upload it, then
    PATCH package/detail with version + lastupdate (title, description, icon ... stay)."""
    group_type = app.strip()
    stg, versions = await _app_versions(deps, group_type)
    if stg is None:
        raise ToolError(f"app '{group_type}' has no package in the App Store; publish it with request_publish_app "
                        "(pass the app id, e.g. 'PuTTY', not the title).")
    newest = versions[0]["version"] if versions else None

    m = await _winget(deps).manifest(winget_id, version) if winget_id else None
    if m is None and not (deviceon_version or version):
        raise ToolError("without winget_id pass the new version (version or deviceon_version).")
    dv = package.normalize_version(deviceon_version or (m["PackageVersion"] if m else version))
    if any(v["version"] == dv for v in versions):
        raise ToolError(f"version {dv} of '{group_type}' is already in the App Store. To replace it, delete that "
                        "version first (request_delete_app with version).")
    if newest and version_key(dv) <= version_key(newest):
        raise ToolError(f"version {dv} is not newer than the newest published version {newest}; devices would not "
                        "see it as an update. Pass a newer version (or deviceon_version).")

    try:
        detail = await deps.client.publish_app_detail(group_type)
    except DeviceOnError:
        detail = {}
    tags = await _call("the operating systems", deps.client.publish_os_tags())
    if target_list or os_tag:
        tgts = targets.resolve(tags, _wanted_targets(target_list, os_tag, architecture))
    else:
        platforms = [str(p) for p in (detail.get("platforms") or versions[0].get("platforms") or [])]
        tgts = targets.from_platforms(tags, platforms) or targets.resolve(tags, [f"windows-{architecture}"])

    title = str(detail.get("title") or group_type)
    b = await _build_targets(deps, m=m, group_type=group_type, dv=dv, title=title, tgts=tgts,
                             installer_type=installer_type, linux_source=linux_source, changelog=changelog,
                             reboot=reboot)
    built = b["built"]
    summary = {
        "app": {"title": title, "app_id": group_type, "version": f"{newest} -> {dv}" if newest else dv},
        "source": _source_summary(m, b),
        "package": _package_summary(b, f"{stg.get('stgName') or ''} (id {stg['stgId']})".strip()),
        "changelog": _text(b["changelog"], 300),
        "keeps": "title, description, categories, keywords, company, support contact, icon, screenshots",
        "scripts": _scripts_summary(b),
    }
    params = {"stg_id": stg["stgId"], "zip_path": built["path"], "zip_name": built["name"], "md5": built["md5"],
              "group_type": group_type, "version": dv, "title": title}
    return await issue_action(deps, VERSION_ACTION, params, summary, b["warnings"], auto_ok=False)


async def execute_version(deps: Deps, params: dict) -> dict:
    package.verify_package(params["zip_path"], params["md5"])
    _stg, versions = await _app_versions(deps, params["group_type"])
    if any(v["version"] == params["version"] for v in versions):
        raise ToolError(f"version {params['version']} was published in the meantime; nothing was uploaded.")
    await _upload_and_wait(deps, params)
    fields = {"version": params["version"], "lastupdate": datetime.now().strftime("%m/%d/%Y")}
    try:
        res = await deps.client.publish_update_detail(params["stg_id"], params["group_type"], fields, None)
        ok = str(res.get("errorCode") or "").upper() == "SUCCESS"
        err = res.get("oprtRetMsg") or res.get("errorCode")
    except DeviceOnError as ex:
        ok, err = False, str(ex)
    out = {"status": "version_published", "app_id": params["group_type"], "version": params["version"],
           "package": params["zip_name"],
           "next": (f"Offer a trial install first: list_trial_devices(app='{params['group_type']}'), ask which "
                    "device is the test machine (installs, checks, cleanly uninstalls), request_trial_install. "
                    f"Devices with '{params['title']}' installed now see {params['version']} as an update "
                    "(list_ota_candidates / check_ota_readiness -> request_ota_install).")}
    if not ok:
        out["store_entry_error"] = (f"the package is uploaded, but the App Store entry still shows the old version "
                                    f"({err}); set it with the Portal's 'Edit App Information'.")
    return out


# ---- versions and deletion ------------------------------------------------------------------------

DELETE_ACTION = "delete_app"


async def list_app_versions(deps: Deps, app: str) -> dict:
    group_type = app.strip()
    stg, versions = await _app_versions(deps, group_type)
    if stg is None:
        raise ToolError(f"app '{group_type}' has no package in the App Store (pass the app id, e.g. 'PuTTY').")
    pkgs = await _call("the app's packages", deps.client.publish_packages_by_type(stg["stgId"], group_type))
    by_version: dict[str, list[str]] = {}
    for p in pkgs:
        name, ver = p.get("pkgName"), p.get("pkgVersion") or p.get("version")
        if name and ver:
            by_version.setdefault(str(ver), []).append(str(name))
    return {"app_id": group_type, "repository_id": stg["stgId"],
            "versions": [{"version": v["version"], "platforms": v.get("platforms") or [],
                          "packages": by_version.get(v["version"], [])} for v in versions],
            "notes": ["Delete one version with request_delete_app(app, version); the whole app without version."]}


async def request_delete_app(deps: Deps, app: str, version: str | None = None) -> dict:
    group_type = app.strip()
    stg, versions = await _app_versions(deps, group_type)
    if stg is None:
        raise ToolError(f"app '{group_type}' has no package in the App Store (pass the app id, e.g. 'PuTTY').")
    stg_id = stg["stgId"]
    warnings = []
    if version:
        v = version.strip()
        if not any(x["version"] == v for x in versions):
            raise ToolError(f"'{group_type}' has no version {v}. Versions: "
                            + ", ".join(x["version"] for x in versions) + ".")
        pkgs = await _call("the app's packages", deps.client.publish_packages_by_type(stg_id, group_type))
        names = sorted({str(p["pkgName"]) for p in pkgs
                        if p.get("pkgName") and str(p.get("pkgVersion") or p.get("version")) == v})
        if not names:
            raise ToolError(f"cannot find the package files of {group_type} {v}; delete it in the Portal.")
        what = f"version {v} of {group_type} ({len(names)} package{'s' if len(names) > 1 else ''})"
        if len(versions) == 1:
            warnings.append("this is the only version: the app disappears from the App Store.")
        elif v == versions[0]["version"]:
            warnings.append(f"this is the newest version; {versions[1]['version']} becomes the newest.")
    else:
        names = []
        what = f"the whole app {group_type} (all {len(versions)} version{'s' if len(versions) > 1 else ''}: " \
               + ", ".join(x["version"] for x in versions) + ")"
        warnings.append("the app disappears from the App Store; publishing it again starts from request_publish_app.")
    try:
        sched = await deps.client.publish_schedule_count(group_type)
    except DeviceOnError:
        sched = None
    if sched:
        warnings.append(f"{sched} OTA schedule(s) use this app; they will fail once the package is gone.")
    warnings.append("Devices that already installed it keep it; removing it from them is request_app_uninstall.")
    summary = {"delete": what, "repository_id": stg_id, "packages": names or None}
    params = {"group_type": group_type, "stg_id": stg_id, "version": version.strip() if version else None,
              "names": names}
    return await issue_action(deps, DELETE_ACTION, params, summary, warnings, auto_ok=False)


async def execute_delete(deps: Deps, params: dict) -> dict:
    group_type, stg_id, names = params["group_type"], params["stg_id"], params["names"]
    try:
        if names:
            await deps.client.publish_delete_packages(stg_id, names)
        else:
            await deps.client.publish_delete_app(stg_id, group_type)
    except DeviceOnError as ex:
        raise ToolError(f"the server refused the delete: {ex}") from ex

    deadline = deps.now_ms() + 120_000
    while True:
        try:
            rows = (await deps.client.publish_delete_status_names(stg_id, names) if names
                    else await deps.client.publish_delete_status_type(stg_id, group_type))
        except DeviceOnError as ex:
            log.info("delete status failed: %s", ex)
            rows = []
        bad = [r for r in rows if str(r.get("status") or "").upper() == "DELETE_END"
               and str(r.get("errorCode") or "").upper() not in ("SUCCESS", "")]
        if bad:
            raise ToolError("the server could not delete: " + "; ".join(
                f"{r.get('pkgName') or r.get('pkgType')}: {r.get('errorMessage') or r.get('errorCode')}" for r in bad))
        if rows and all(str(r.get("status") or "").upper() == "DELETE_END" for r in rows):
            break
        if deps.now_ms() >= deadline:
            raise ToolError("the delete did not finish within 2 minutes; check App management in the Portal.")
        await deps.sleep(2)

    # The by-type status reports success when the account owns no package of the app, so check what is left.
    _stg, left = await _app_versions(deps, group_type)
    remaining = [v["version"] for v in left if not params["version"] or v["version"] == params["version"]]
    if remaining:
        raise ToolError(f"the server reported success but {group_type} still has version(s) "
                        f"{', '.join(remaining)} (owned by another account?). Check it in the Portal.")
    return {"status": "deleted", "app_id": group_type, "version": params["version"] or "all",
            "remaining_versions": [v["version"] for v in left]}
