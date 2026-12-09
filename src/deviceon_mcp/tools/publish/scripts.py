"""Install / uninstall scripts for a DeviceOn app package, generated from the winget installer entry.

The agent runs Deploy.xml's DeployFileName (install) and RemoveFileName (uninstall) with system rights. Since
commit 48cd043cf (2020) the server does NOT download the package again for an uninstall (UpgradeCtrlCore.
UninstallPackage -> RemovePackage, no URL in the command): the agent uninstalls with what it kept on the device,
and the rest of the package folder is gone by then. So each script is ONE self-contained file:

- install.bat:   snapshots the Uninstall registry keys, runs the installer silently (switches by installer type,
                 or the manifest's own), maps "success, reboot needed" codes to 0, then identifies the ONE entry
                 the app registered and records its registry path in %ProgramData%\\DeviceOn\\apps\\<app>.arp
                 (outside the package folder, so it is still there at uninstall time). Exit 2 when the installer
                 said success but no single entry can be identified.
- uninstall.bat: uninstalls exactly that recorded entry. Without a record (packages built by older versions)
                 it looks up the ProductCode, then an EXACT display name; several matches -> exit 5, it never
                 guesses. Runs msiexec /x or its (Quiet)UninstallString, then waits until THAT registry key is
                 gone (NSIS uninstallers hand over to a temp copy and return at once). Needs no other file.

Identifying the entry, in order: ProductCode (ARP key name) -> keys that are new since the snapshot (by exact
name, or the only visible new one) -> the recorded entry if it still exists (reinstall) -> exact display name,
unique. Display names are compared after normalising (case, version numbers, bitness and parentheses dropped),
never by prefix: "Git" must not match "GitHub Desktop" or "Git LFS".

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


def _app_names(manifest: dict, inst: dict) -> list[str]:
    """Display names the app registers under. Matched EXACTLY after normalising (case, version numbers, bitness
    and parentheses removed), never as a prefix: "Git" must not match "GitHub Desktop" or "Git LFS"."""
    names = [e.get("DisplayName") for e in inst.get("AppsAndFeaturesEntries") or [] if isinstance(e, dict)]
    pkg = str(manifest.get("PackageName") or "").strip()
    names.append(re.sub(r"\s*\([^)]*\)\s*$", "", pkg))  # "Mozilla Firefox (en-US)" -> "Mozilla Firefox"
    out: list[str] = []
    for n in names:
        n = str(n or "").strip()
        if len(n) >= 2 and n not in out:
            out.append(n)
    return out


def _publishers(manifest: dict, inst: dict) -> list[str]:
    """Publisher names; only used to break a tie when several entries have the same display name."""
    pubs = [e.get("Publisher") for e in inst.get("AppsAndFeaturesEntries") or [] if isinstance(e, dict)]
    pubs.append(manifest.get("Publisher"))
    out: list[str] = []
    for n in pubs:
        n = str(n or "").strip()
        if n and n not in out:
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


def _safe_app_id(app_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", str(app_id or "")).strip("._") or "app"


def script_bytes(name: str, content: str) -> bytes:
    """UTF-8 without BOM: cmd only reads the ASCII batch part, the PowerShell part reads the file as UTF-8."""
    return content.encode("utf-8")


def build_scripts(manifest: dict, inst: dict, file_name: str, app_id: str) -> dict[str, str]:
    """{file name: content} for install.bat and uninstall.bat (CRLF line ends, each self-contained).

    app_id (the DeviceOn groupType) names the file that records which registry entry the install created."""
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

    finder = _FINDER.format(
        app_id=_ps_str(_safe_app_id(app_id)),
        keys=", ".join(_ps_str(k) for k in _key_names(inst)),
        names=", ".join(_ps_str(n) for n in _app_names(manifest, inst)),
        publishers=", ".join(_ps_str(n) for n in _publishers(manifest, inst)),
    )

    install = (
        "@echo off\r\n"
        f"rem DeviceOn install script for {_bat_comment(title)} ({t}), generated by deviceon-mcp\r\n"
        f"rem Source: {_bat_comment(str(inst.get('InstallerUrl') or ''))}\r\n"
        "setlocal\r\n"
        'cd /d "%~dp0"\r\n'
        f"{_PS}"
        "rem snapshot Programs and Features, to see which entry the installer adds (PowerShell part below)\r\n"
        'set "DVO_STEP=before"\r\n'
        f"{_RUN_SELF}\r\n"
        f"{cmd}\r\n"
        "set RC=%ERRORLEVEL%\r\n"
        + "".join(f'if "%RC%"=="{c}" set RC=0\r\n' for c in ok_codes) +
        'if not "%RC%"=="0" (\r\n'
        "  echo installer failed with exit code %RC%\r\n"
        "  exit /b %RC%\r\n"
        ")\r\n"
        "rem identify the app in Programs and Features and record its entry for uninstall.bat\r\n"
        'set "DVO_STEP=after"\r\n'
        f"{_RUN_SELF}\r\n"
        "if errorlevel 1 (\r\n"
        "  echo installer reported success but the app could not be identified in Programs and Features\r\n"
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
# PowerShell 2 compatible. Functions that return lists write the items to the pipeline; callers wrap them in @().
_FINDER = r"""# DeviceOn: find the app in Programs and Features (generated by deviceon-mcp)
$AppId = {app_id}
$KeyNames = @({keys})
$AppNames = @({names})
$Publishers = @({publishers})
$UninstallRoots = @('HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall', 'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall', 'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall')
$MarkerFile = Join-Path $env:ProgramData ('DeviceOn\apps\' + $AppId + '.arp')

function Get-UninstallEntries {{
    foreach ($r in $UninstallRoots) {{
        if (Test-Path $r) {{
            Get-ChildItem $r -ErrorAction SilentlyContinue | ForEach-Object {{
                Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue
            }}
        }}
    }}
}}

# "7-Zip 23.01 (x64)" -> "7-zip", "Mozilla Firefox (x64 en-US)" -> "mozilla firefox", "Git LFS version 3.4.0"
# (Inno's default "<name> version <x>") -> "git lfs", "GitHub Desktop" stays.
function Get-NormName([string]$s) {{
    if (-not $s) {{ return '' }}
    $s = $s.ToLowerInvariant()
    $s = [regex]::Replace($s, '\([^)]*\)|\[[^\]]*\]', ' ')
    $s = [regex]::Replace($s, '(^|\s)(((version|release)\s+)?v?\d+(\.\d+)+[0-9a-z.+-]*|x64|x86|amd64|arm64|\d+-bit)(?=\s|$)', ' ')
    $s = [regex]::Replace($s, '\s+', ' ')
    return $s.Trim([char[]]' -,')
}}

function Get-Label($e) {{ return ([string]$e.DisplayName + ' ' + [string]$e.DisplayVersion + ' [' + $e.PSChildName + ']') }}

# Entries whose display name equals one of $AppNames (exactly, after normalising). Publisher only breaks ties.
function Find-ByName($entries) {{
    $want = @($AppNames | ForEach-Object {{ Get-NormName $_ }} | Where-Object {{ $_ }})
    $hits = @($entries | Where-Object {{ $_.DisplayName -and ($want -contains (Get-NormName $_.DisplayName)) }})
    if ($hits.Count -gt 1 -and $Publishers.Count -gt 0) {{
        $pubs = @($Publishers | ForEach-Object {{ ([string]$_).Trim().ToLowerInvariant() }})
        $byPub = @($hits | Where-Object {{ $_.Publisher -and ($pubs -contains ([string]$_.Publisher).Trim().ToLowerInvariant()) }})
        if ($byPub.Count -gt 0) {{ $hits = $byPub }}
    }}
    $hits
}}

function Find-ByKey($entries) {{
    foreach ($k in $KeyNames) {{
        $hit = @($entries | Where-Object {{ $_.PSChildName -eq $k }})
        if ($hit.Count -gt 0) {{ return $hit[0] }}
    }}
    return $null
}}

# The entry install.bat recorded, if it still exists.
function Get-RecordedEntry {{
    if (-not (Test-Path -LiteralPath $MarkerFile)) {{ return $null }}
    $p = ([IO.File]::ReadAllText($MarkerFile)).Trim()
    if ($p -and (Test-Path -LiteralPath $p)) {{ return (Get-ItemProperty -LiteralPath $p -ErrorAction SilentlyContinue) }}
    return $null
}}
"""

_CHECK = r"""
$BeforeFile = Join-Path $env:TEMP ('deviceon_' + $AppId + '_arp_before.txt')
if ($env:DVO_STEP -eq 'before') {
    $paths = @(Get-UninstallEntries | ForEach-Object { [string]$_.PSPath })
    [IO.File]::WriteAllText($BeforeFile, ($paths -join "`r`n"))
    exit 0
}

$all = @(Get-UninstallEntries | Where-Object { $_.DisplayName })
$how = 'product code'
$app = Find-ByKey $all
if (-not $app -and (Test-Path -LiteralPath $BeforeFile)) {
    $before = @([IO.File]::ReadAllLines($BeforeFile))
    $new = @($all | Where-Object { $before -notcontains [string]$_.PSPath })
    $named = @(Find-ByName $new)
    $visible = @($new | Where-Object { $_.SystemComponent -ne 1 -and -not $_.ParentKeyName })
    $how = 'new entry'
    if ($named.Count -eq 1) { $app = $named[0] }
    elseif ($named.Count -eq 0 -and $visible.Count -eq 1) { $app = $visible[0] }
}
if (-not $app) { $app = Get-RecordedEntry; $how = 'recorded entry' }
if (-not $app) {
    $named = @(Find-ByName $all)
    $how = 'display name'
    if ($named.Count -eq 1) { $app = $named[0] }
    elseif ($named.Count -gt 1) {
        Write-Output ('several entries match, cannot tell which one is this app: ' + (($named | ForEach-Object { Get-Label $_ }) -join '; '))
    }
}
Remove-Item -LiteralPath $BeforeFile -Force -ErrorAction SilentlyContinue
if (-not $app) { Write-Output 'not identified in Programs and Features'; exit 1 }

$dir = Split-Path -Parent $MarkerFile
if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
[IO.File]::WriteAllText($MarkerFile, [string]$app.PSPath)
Write-Output ('installed: ' + (Get-Label $app) + ', found by ' + $how)
exit 0
"""

_UNINSTALL = r"""
$UninstallSilent = {silent}
$TimeoutSec = 600

$app = Get-RecordedEntry
if (-not $app) {{
    # no record (built by an older deviceon-mcp, or the entry is already gone): ProductCode, then exact name
    $all = @(Get-UninstallEntries)
    $app = Find-ByKey $all
    if (-not $app) {{
        $named = @(Find-ByName $all)
        if ($named.Count -gt 1) {{
            Write-Output ('refusing to guess, several entries match: ' + (($named | ForEach-Object {{ Get-Label $_ }}) -join '; '))
            exit 5
        }}
        if ($named.Count -eq 1) {{ $app = $named[0] }}
    }}
}}
if (-not $app) {{
    Remove-Item -LiteralPath $MarkerFile -Force -ErrorAction SilentlyContinue
    Write-Output 'not installed, nothing to remove'
    exit 0
}}
$target = [string]$app.PSPath
Write-Output ('removing ' + (Get-Label $app))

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

# wait for THIS entry to go away; looking the app up again could find a different program
$deadline = (Get-Date).AddSeconds($TimeoutSec)
while ((Get-Date) -lt $deadline) {{
    if (-not (Test-Path -LiteralPath $target)) {{
        Remove-Item -LiteralPath $MarkerFile -Force -ErrorAction SilentlyContinue
        Write-Output 'uninstalled'
        exit 0
    }}
    Start-Sleep -Seconds 3
}}
Write-Output 'uninstaller finished but the app is still registered'
exit 4
"""
