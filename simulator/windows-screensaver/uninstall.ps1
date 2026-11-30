<#
.SYNOPSIS
  Undoes scenario 7: removes the at-logon task, restores the user's original screen-saver settings,
  stops hmi_panel.exe and deletes the installed files.

.DESCRIPTION
  Run it as the same user, in that user's desktop session (like install.ps1).
  The original settings come from <InstallDir>\backup.json written by the first install.ps1; without
  it the screen saver is simply turned off.
  The 'DeviceOnSim' event source is kept (scenario 4 uses it too, and old events stay readable).

.EXAMPLE
  .\uninstall.ps1
  .\uninstall.ps1 -KeepFiles   # keep the exe, the log and backup.json
#>
[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'DeviceOnSim\ScreenSaver'),
    [switch]$KeepFiles
)
$ErrorActionPreference = 'Stop'
$TaskPath = '\DeviceOnSim\'
$TaskName = 'DesktopLockPolicy'

# Task first, so nothing re-applies the settings after we restore them.
if (Get-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath -Confirm:$false
    Write-Host "Removed task $TaskPath$TaskName"
} else {
    Write-Host "Task $TaskPath$TaskName not found"
}

# Remove the \DeviceOnSim\ task folder if nothing else (e.g. other scenarios) is left in it.
try {
    $svc = New-Object -ComObject 'Schedule.Service'
    $svc.Connect()
    $folder = $svc.GetFolder($TaskPath.TrimEnd('\'))
    if ($folder.GetTasks(1).Count -eq 0 -and $folder.GetFolders(0).Count -eq 0) {
        $svc.GetFolder('\').DeleteFolder($TaskPath.Trim('\'), 0)
    }
} catch {
    # folder already gone or not ours to delete
}

$policy = Join-Path $InstallDir 'desktop_policy.ps1'
if (-not (Test-Path $policy)) { $policy = Join-Path $PSScriptRoot 'desktop_policy.ps1' }
$backup = Join-Path $InstallDir 'backup.json'
if (Test-Path $backup) {
    $b = Get-Content -Path $backup -Raw | ConvertFrom-Json
    & $policy -Active ([int]$b.Active) -TimeoutSeconds ([int]$b.TimeoutSeconds) -Secure ([int]$b.Secure) -Saver ([string]$b.Saver)
    Write-Host "Restored the settings saved at $($b.SavedAt)"
} else {
    & $policy -Active 0
    Write-Warning "No backup found at $backup; turned the screen saver off instead."
}

$procs = Get-Process -Name 'hmi_panel' -ErrorAction SilentlyContinue
if ($procs) {
    $procs | Stop-Process -Force
    Write-Host "Stopped hmi_panel.exe (pid $($procs.Id -join ', '))"
}

if (-not $KeepFiles -and (Test-Path $InstallDir)) {
    Remove-Item -Recurse -Force $InstallDir
    Write-Host "Deleted $InstallDir"
}
