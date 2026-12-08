"""winget id -> NVD CPE (vendor:product) table, and matching DeviceOn App Store apps to it.

The App Store does not record which winget package an app was published from, so an app is matched by its title
or app id (groupType) against each entry's names, deterministically; anything not matched is reported as
unmapped, never guessed. Extend the table with DEVICEON_CPE_MAP (a JSON file) or the tool's app_map argument.

CPE vendor/product strings are NVD's (https://nvd.nist.gov/products/cpe), escaped as in CPE 2.3 formatted
strings ('notepad\\+\\+'). Only part 'a' (applications) is used.
"""

from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass, field

from mcp.server.fastmcp.exceptions import ToolError


@dataclass(frozen=True)
class CpeEntry:
    winget_id: str          # winget package id; may be a pattern ('Python.Python.3.*')
    cpe: str                # 'vendor:product' as NVD spells it (CPE 2.3 escaping)
    names: tuple[str, ...] = field(default_factory=tuple)   # App Store titles / app ids; '*' patterns allowed

    @property
    def vendor(self) -> str:
        return split_cpe(self.cpe)[0]

    @property
    def product(self) -> str:
        return split_cpe(self.cpe)[1]

    @property
    def match_string(self) -> str:
        return f"cpe:2.3:a:{self.vendor}:{self.product}"


BUILTIN: tuple[CpeEntry, ...] = (
    CpeEntry("7zip.7zip", "7-zip:7-zip", ("7-Zip", "7zip")),
    CpeEntry("Notepad++.Notepad++", r"notepad-plus-plus:notepad\+\+", ("Notepad++", "NotepadPlusPlus")),
    CpeEntry("PuTTY.PuTTY", "putty:putty", ("PuTTY",)),
    CpeEntry("WinSCP.WinSCP", "winscp:winscp", ("WinSCP",)),
    CpeEntry("VideoLAN.VLC", "videolan:vlc_media_player", ("VLC", "VLC media player")),
    CpeEntry("Mozilla.Firefox", "mozilla:firefox", ("Firefox", "Mozilla Firefox")),
    CpeEntry("Mozilla.Firefox.ESR", "mozilla:firefox_esr", ("Firefox ESR", "Mozilla Firefox ESR")),
    CpeEntry("Mozilla.Thunderbird", "mozilla:thunderbird", ("Thunderbird", "Mozilla Thunderbird")),
    CpeEntry("Google.Chrome", "google:chrome", ("Google Chrome", "Chrome")),
    CpeEntry("Microsoft.Edge", "microsoft:edge_chromium", ("Microsoft Edge",)),
    CpeEntry("Microsoft.VisualStudioCode", "microsoft:visual_studio_code", ("Visual Studio Code", "VSCode")),
    CpeEntry("Microsoft.PowerShell", "microsoft:powershell", ("PowerShell", "PowerShell 7")),
    CpeEntry("Git.Git", "git-scm:git", ("Git", "Git for Windows")),
    CpeEntry("Python.Python.3.*", "python:python", ("Python", "Python 3*", "Python3*")),
    CpeEntry("OpenJS.NodeJS*", "nodejs:node.js", ("Node.js", "NodeJS", "Node.js LTS")),
    CpeEntry("WiresharkFoundation.Wireshark", "wireshark:wireshark", ("Wireshark",)),
    CpeEntry("RARLab.WinRAR", "rarlab:winrar", ("WinRAR",)),
    CpeEntry("TheDocumentFoundation.LibreOffice", "libreoffice:libreoffice", ("LibreOffice",)),
    CpeEntry("KeePassXCTeam.KeePassXC", "keepassxc:keepassxc", ("KeePassXC",)),
    CpeEntry("DominikReichl.KeePass", "keepass:keepass", ("KeePass",)),
    CpeEntry("TimKosse.FileZilla.Client", "filezilla-project:filezilla_client", ("FileZilla", "FileZilla Client")),
    CpeEntry("Oracle.VirtualBox", "oracle:vm_virtualbox", ("VirtualBox", "Oracle VM VirtualBox")),
    CpeEntry("GIMP.GIMP*", "gimp:gimp", ("GIMP",)),
    CpeEntry("Docker.DockerDesktop", "docker:desktop", ("Docker Desktop",)),
    CpeEntry("OpenVPNTechnologies.OpenVPN", "openvpn:openvpn", ("OpenVPN",)),
    CpeEntry("AnyDeskSoftwareGmbH.AnyDesk", "anydesk:anydesk", ("AnyDesk",)),
    CpeEntry("Audacity.Audacity", "audacityteam:audacity", ("Audacity",)),
    CpeEntry("Greenshot.Greenshot", "getgreenshot:greenshot", ("Greenshot",)),
    CpeEntry("Insecure.Nmap", "nmap:nmap", ("Nmap",)),
    CpeEntry("ShiningLight.OpenSSL*", "openssl:openssl", ("OpenSSL",)),
    CpeEntry("cURL.cURL", "haxx:curl", ("curl", "cURL")),
    CpeEntry("SumatraPDF.SumatraPDF", "sumatrapdfreader:sumatrapdf", ("SumatraPDF", "Sumatra PDF")),
    CpeEntry("IrfanSkiljan.IrfanView", "irfanview:irfanview", ("IrfanView",)),
    CpeEntry("EclipseFoundation.Mosquitto", "eclipse:mosquitto", ("Mosquitto", "Eclipse Mosquitto")),
    CpeEntry("GlavSoft.TightVNC", "tightvnc:tightvnc", ("TightVNC",)),
    CpeEntry("uvncbvba.UltraVnc", "uvnc:ultravnc", ("UltraVNC",)),
)


def split_cpe(cpe: str) -> tuple[str, str]:
    """'vendor:product', 'cpe:2.3:a:vendor:product[:...]' -> (vendor, product), lower case, CPE escaping kept."""
    parts = re.split(r"(?<!\\):", cpe.strip())
    if len(parts) >= 5 and parts[0].lower() == "cpe" and parts[1] == "2.3":
        if parts[2].lower() != "a":
            raise ToolError(f"CPE '{cpe}' is not an application CPE (part must be 'a').")
        parts = parts[3:5]
    if len(parts) != 2 or not all(parts) or "*" in parts:
        raise ToolError(f"'{cpe}' is not a CPE: use 'vendor:product' or 'cpe:2.3:a:vendor:product'.")
    return parts[0].lower(), parts[1].lower()


def norm(name: str) -> str:
    """Name for matching: lower case, '+' -> 'plus', only letters and digits ('Notepad++' -> 'notepadplusplus')."""
    return re.sub(r"[^a-z0-9*]", "", str(name or "").lower().replace("+", "plus"))


def load_entries(path: str | None) -> tuple[CpeEntry, ...]:
    """Built-in table plus DEVICEON_CPE_MAP: a JSON list of {"winget_id", "cpe", "names"?} or {winget_id: cpe}.
    File entries come first, so they override built-in ones for the same app."""
    if not path:
        return BUILTIN
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError) as ex:
        raise ToolError(f"cannot read DEVICEON_CPE_MAP ({path}): {ex}") from ex
    items = [{"winget_id": k, "cpe": v} for k, v in raw.items()] if isinstance(raw, dict) else raw
    extra = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or not it.get("winget_id") or not it.get("cpe"):
            raise ToolError(f"DEVICEON_CPE_MAP ({path}): every entry needs winget_id and cpe, got {it!r}.")
        v, p = split_cpe(str(it["cpe"]))
        extra.append(CpeEntry(str(it["winget_id"]), f"{v}:{p}", tuple(str(n) for n in it.get("names") or ())))
    return tuple(extra) + BUILTIN


def by_winget_id(entries: tuple[CpeEntry, ...], winget_id: str) -> CpeEntry | None:
    wid = winget_id.strip().lower()
    return next((e for e in entries if fnmatch.fnmatchcase(wid, e.winget_id.lower())), None)


def _name_matches(entry: CpeEntry, candidates: list[str]) -> bool:
    for n in entry.names:
        pat = norm(n)
        if any(c and fnmatch.fnmatchcase(c, pat) for c in candidates):
            return True
    return False


@dataclass(frozen=True)
class Mapping:
    winget_id: str | None
    vendor: str
    product: str
    source: str             # 'table', 'app_map', 'app_map (winget id)'

    @property
    def cpe(self) -> str:
        return f"cpe:2.3:a:{self.vendor}:{self.product}"


def resolve(entries: tuple[CpeEntry, ...], app_id: str, title: str | None,
            overrides: dict[str, str] | None = None) -> Mapping | None:
    """CPE of an App Store app: app_map (by app id or title; a winget id or a CPE) first, then the table's names
    against the title, then against the app id. None when nothing matches."""
    for key, val in (overrides or {}).items():
        if norm(key) in (norm(app_id), norm(title or "")):
            val = str(val).strip()
            if val.lower().startswith("cpe:") or (":" in val and "." not in val.split(":")[0]):
                v, p = split_cpe(val)
                return Mapping(None, v, p, "app_map")
            e = by_winget_id(entries, val)
            if e is None:
                raise ToolError(f"app_map: winget id '{val}' (for '{key}') is not in the CPE table; give its CPE "
                                "instead, e.g. 'cpe:2.3:a:vendor:product'.")
            return Mapping(val, e.vendor, e.product, "app_map (winget id)")
    for cands in ([norm(title or "")], [norm(app_id)]):
        e = next((e for e in entries if _name_matches(e, cands)), None)
        if e is not None:
            return Mapping(e.winget_id, e.vendor, e.product, "table")
    return None
