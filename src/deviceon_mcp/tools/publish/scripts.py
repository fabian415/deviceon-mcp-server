"""Install / uninstall scripts for a DeviceOn app package, generated from the winget installer entry.

The agent runs Deploy.xml's DeployFileName (install) and RemoveFileName (uninstall) with system rights. Since
commit 48cd043cf (2020) the server does NOT download the package again for an uninstall (UpgradeCtrlCore.
UninstallPackage -> RemovePackage, no URL in the command): the agent uninstalls with what it kept on the device,
and the rest of the package folder is gone by then. So each script is ONE self-contained file:

- install.bat:   runs the installer silently (switches by installer type, or the manifest's own), maps
                 "success, reboot needed" codes to 0, then checks Programs and Features: exit 2 when the
                 installer said success but nothing got registered.
- uninstall.bat: finds the app in the Uninstall registry keys (by ARP key / ProductCode first, then by display
                 name), runs msiexec /x or its (Quiet)UninstallString, and waits until the entry is gone
                 (NSIS uninstallers hand over to a temp copy and return at once). Needs no other file.

Both are batch/PowerShell hybrids: the batch part runs PowerShell, which reads the same file and executes what
follows the '##PS-BEGIN##' marker (cmd has exited before it reaches that line). PowerShell 2 compatible. Files
are UTF-8 without BOM (a BOM would break '@echo off'); the PowerShell part reads them as UTF-8, so non-ASCII
display names work.

Only Windows installer types winget can run silently are supported: msi, wix, nullsoft, inno, burn, and exe
when the manifest gives a silent switch. msix/appx/zip/portable are not (phase 2).
"""

from __future__ import annotations

import re
from urllib.parse import unquote, urlparse

from mcp.server.fastmcp.exceptions import ToolError

SUPPORTED_TYPES = ("wix", "msi", "nullsoft", "inno", "burn", "exe")
# Preference when several installers fit: MSI first (clean ProductCode uninstall), then well-known silent types.
TYPE_ORDER = {t: i for i, t in enumerate(SUPPORTED_TYPES)}

_INSTALL_SILENT = {
    "msi": "/qn /norestart",
    "wix": "/qn /norestart",
    "nullsoft": "/S",
    "inno": "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP-",
    "burn": "/quiet /norestart",
}
_UNINSTALL_SILENT = {
    "nullsoft": "/S",
    "inno": "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART",
    "burn": "/quiet /norestart",
}
_REBOOT_OK = (3010, 1641)

INSTALL_FILE = "install.bat"
UNINSTALL_FILE = "uninstall.bat"
PS_MARKER = "##PS-BEGIN##"

_PS = (
    'set "PS=%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"\r\n'
    'if exist "%SystemRoot%\\Sysnative\\WindowsPowerShell\\v1.0\\powershell.exe" '
    'set "PS=%SystemRoot%\\Sysnative\\WindowsPowerShell\\v1.0\\powershell.exe"\r\n'
    'set "DVO_SELF=%~f0"\r\n'
)
# Runs the PowerShell part of this very file. The marker is split in two here so that it occurs only once in the
# file, at the start of the PowerShell part.
_RUN_SELF = ('"%PS%" -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command '
             '"$t=[IO.File]::ReadAllText($env:DVO_SELF,[Text.Encoding]::UTF8); '
             "$m='##'+'PS-BEGIN##'; iex $t.Substring($t.IndexOf($m))\"")


def installer_type(inst: dict) -> str:
    return str(inst.get("InstallerType") or "").lower()


def silent_switch(inst: dict) -> str | None:
    """The switches that make this installer silent, or None if winget does not know any."""
    sw = inst.get("InstallerSwitches") or {}
    own = sw.get("Silent") or sw.get("SilentWithProgress")
    if own:
        return str(own).strip()
    return _INSTALL_SILENT.get(installer_type(inst))


def unsupported_reason(inst: dict) -> str | None:
    t = installer_type(inst)
    if t not in SUPPORTED_TYPES:
        return f"installer type '{t or '?'}' is not supported yet (supported: {', '.join(SUPPORTED_TYPES)})"
    if t == "exe" and not silent_switch(inst):
        return "exe installer without a known silent switch"
    return None


def safe_file_name(url: str, inst: dict, fallback_stem: str) -> str:
    """Installer file name for the package: the URL's last path segment, reduced to [A-Za-z0-9._+-] so it can
    be used unquoted-safe in batch files, with the extension the installer type needs."""
    name = unquote(urlparse(url).path.rsplit("/", 1)[-1])
    name = re.sub(r"[^A-Za-z0-9._+-]", "_", name).strip("._")
    ext = ".msi" if installer_type(inst) in ("msi", "wix") else ".exe"
    if not name.lower().endswith(ext):
        name = re.sub(r"[^A-Za-z0-9._+-]", "_", fallback_stem) + ext
    return name[-120:]


def _bat_comment(text: str) -> str:
    return re.sub(r"[\r\n%^&|<>]", " ", text)[:200]


def _ps_str(text: str) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def _name_prefixes(manifest: dict, inst: dict) -> list[str]:
    names = [e.get("DisplayName") for e in inst.get("AppsAndFeaturesEntries") or [] if isinstance(e, dict)]
    pkg = str(manifest.get("PackageName") or "").strip()
    names.append(re.sub(r"\s*\([^)]*\)\s*$", "", pkg))  # "Mozilla Firefox (en-US)" -> "Mozilla Firefox"
    out: list[str] = []
    for n in names:
        n = str(n or "").strip()
        if len(n) >= 3 and n not in out:
            out.append(n)
    return out


def _key_names(inst: dict) -> list[str]:
    keys = [inst.get("ProductCode")]
    keys += [e.get("ProductCode") for e in inst.get("AppsAndFeaturesEntries") or [] if isinstance(e, dict)]
    out: list[str] = []
    for k in keys:
        k = str(k or "").strip()
        if k and k not in out:
            out.append(k)
    return out


def script_bytes(name: str, content: str) -> bytes:
    """UTF-8 without BOM: cmd only reads the ASCII batch part, the PowerShell part reads the file as UTF-8."""
    return content.encode("utf-8")


def build_scripts(manifest: dict, inst: dict, file_name: str) -> dict[str, str]:
    """{file name: content} for install.bat and uninstall.bat (CRLF line ends, each self-contained)."""
    reason = unsupported_reason(inst)
    if reason:
        raise ToolError(reason)
    t = installer_type(inst)
    title = f"{manifest.get('PackageName') or manifest.get('PackageIdentifier')} {manifest.get('PackageVersion')}"
    switches = silent_switch(inst) or ""
    custom = str((inst.get("InstallerSwitches") or {}).get("Custom") or "").strip()
    args = " ".join(x for x in (switches, custom) if x)
    if t in ("msi", "wix"):
        cmd = f'start "" /wait msiexec.exe /i "{file_name}" {args} /l*v "%TEMP%\\deviceon_{file_name}.log"'
    else:
        cmd = f'start "" /wait "{file_name}" {args}'.rstrip()
    own_ok = {int(c) for c in inst.get("InstallerSuccessCodes") or [] if str(c).lstrip("-").isdigit()}
    ok_codes = sorted(({*_REBOOT_OK} | own_ok) - {0})

    keys = ", ".join(_ps_str(k) for k in _key_names(inst))
    prefixes = ", ".join(_ps_str(n) for n in _name_prefixes(manifest, inst))
    finder = _FINDER.format(keys=keys, prefixes=prefixes)

    install = (
        "@echo off\r\n"
        f"rem DeviceOn install script for {_bat_comment(title)} ({t}), generated by deviceon-mcp\r\n"
        f"rem Source: {_bat_comment(str(inst.get('InstallerUrl') or ''))}\r\n"
        "setlocal\r\n"
        'cd /d "%~dp0"\r\n'
        f"{_PS}"
        f"{cmd}\r\n"
        "set RC=%ERRORLEVEL%\r\n"
        + "".join(f'if "%RC%"=="{c}" set RC=0\r\n' for c in ok_codes) +
        'if not "%RC%"=="0" (\r\n'
        "  echo installer failed with exit code %RC%\r\n"
        "  exit /b %RC%\r\n"
        ")\r\n"
        "rem check Programs and Features (PowerShell part below)\r\n"
        f"{_RUN_SELF}\r\n"
        "if errorlevel 1 (\r\n"
        "  echo installer reported success but the app is not registered in Programs and Features\r\n"
        "  exit /b 2\r\n"
        ")\r\n"
        "exit /b 0\r\n"
        f"{PS_MARKER}\r\n"
        + (finder + _CHECK).replace("\n", "\r\n")
    )
    uninstall = (
        "@echo off\r\n"
        f"rem DeviceOn uninstall script for {_bat_comment(title)}, generated by deviceon-mcp\r\n"
        "rem Self-contained: on uninstall the agent no longer has the rest of the package.\r\n"
        "setlocal\r\n"
        f"{_PS}"
        f"{_RUN_SELF}\r\n"
        "exit /b %ERRORLEVEL%\r\n"
        f"{PS_MARKER}\r\n"
        + (finder + _UNINSTALL.format(silent=_ps_str(_UNINSTALL_SILENT.get(t, "")))).replace("\n", "\r\n")
    )
    return {INSTALL_FILE: install, UNINSTALL_FILE: uninstall}


# PowerShell parts. They run through Invoke-Expression: no param() block; 'exit N' ends PowerShell with code N.
_FINDER = r"""# DeviceOn: find the app in Programs and Features (generated by deviceon-mcp)
$KeyNames = @({keys})
$NamePrefixes = @({prefixes})

function Get-UninstallEntries {{
    $roots = @('HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall',
               'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall',
               'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall')
    foreach ($r in $roots) {{
        if (Test-Path $r) {{
            Get-ChildItem $r -ErrorAction SilentlyContinue | ForEach-Object {{
                Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue
            }}
        }}
    }}
}}

function Find-App {{
    $all = @(Get-UninstallEntries)
    foreach ($k in $KeyNames) {{
        $hit = $all | Where-Object {{ $_.PSChildName -eq $k }} | Select-Object -First 1
        if ($hit) {{ return $hit }}
    }}
    foreach ($n in $NamePrefixes) {{
        $hit = $all | Where-Object {{ $_.DisplayName -and $_.DisplayName.StartsWith($n, [StringComparison]::OrdinalIgnoreCase) }} |
            Select-Object -First 1
        if ($hit) {{ return $hit }}
    }}
    return $null
}}
"""

_CHECK = r"""
$app = Find-App
if ($app) { Write-Output ('installed: ' + $app.DisplayName + ' ' + $app.DisplayVersion); exit 0 }
Write-Output 'not installed'
exit 1
"""

_UNINSTALL = r"""
$UninstallSilent = {silent}
$TimeoutSec = 600

$app = Find-App
if (-not $app) {{ Write-Output 'not installed, nothing to remove'; exit 0 }}

if ($app.PSChildName -match '^\{{[0-9A-Fa-f-]{{36}}\}}$' -and $app.WindowsInstaller -eq 1) {{
    $p = Start-Process -FilePath 'msiexec.exe' -ArgumentList @('/x', $app.PSChildName, '/qn', '/norestart') -Wait -PassThru
}} else {{
    $cmd = $app.QuietUninstallString
    if (-not $cmd) {{
        $cmd = $app.UninstallString
        if ($cmd -and $UninstallSilent) {{ $cmd = $cmd + ' ' + $UninstallSilent }}
    }}
    if (-not $cmd) {{ Write-Output 'no uninstall command registered'; exit 3 }}
    if ($cmd -match '^\s*"([^"]+)"\s*(.*)$') {{ $exe = $Matches[1]; $argLine = $Matches[2] }}
    elseif ($cmd -match '^\s*(.+?\.exe)\s*(.*)$') {{ $exe = $Matches[1]; $argLine = $Matches[2] }}
    else {{ $exe = $cmd; $argLine = '' }}
    if ($argLine) {{ $p = Start-Process -FilePath $exe -ArgumentList $argLine -Wait -PassThru }}
    else {{ $p = Start-Process -FilePath $exe -Wait -PassThru }}
}}
$rc = $p.ExitCode
if ($rc -eq 3010 -or $rc -eq 1641 -or $rc -eq 1605) {{ $rc = 0 }}
if ($rc -ne 0) {{ Write-Output ('uninstaller exit code ' + $rc); exit $rc }}

$deadline = (Get-Date).AddSeconds($TimeoutSec)
while ((Get-Date) -lt $deadline) {{
    if (-not (Find-App)) {{ Write-Output 'uninstalled'; exit 0 }}
    Start-Sleep -Seconds 3
}}
Write-Output 'uninstaller finished but the app is still registered'
exit 4
"""
