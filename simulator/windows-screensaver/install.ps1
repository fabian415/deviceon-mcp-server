<#
.SYNOPSIS
  Scenario 7: a screen saver (optionally with lock) hides the HMI screen after a short idle time.

.DESCRIPTION
  For the CURRENT user. Run it in that user's own desktop session (a normal PowerShell window on the
  device, not "Run as different user" and not through the DeviceOn terminal, which is SYSTEM):

    1. backs up the current screen-saver settings to <InstallDir>\backup.json (first run only, so
       re-running never overwrites the original values; uninstall.ps1 puts them back),
    2. copies hmi_panel.exe and desktop_policy.ps1 to <InstallDir> and starts hmi_panel.exe, a fake
       HMI screen that logs when it gets hidden (Application events 3201/3202/3203, source DeviceOnSim),
    3. turns the screen saver on: -Saver after -TimeoutSeconds without input; with -Secure, resuming
       shows the lock screen ("On resume, display logon screen"),
    4. with -Persist, registers \DeviceOnSim\DesktopLockPolicy, an at-logon task that re-applies the
       settings (like an IT logon script), so a fix that only changes the settings comes back at the
       next logon until the task is disabled too.

  Afterwards do not touch the keyboard or mouse (KVM input counts too): after -TimeoutSeconds the HMI
  disappears. A DeviceOn screenshot does not count as input.

  Without -Secure the whole scenario can be fixed remotely (stop the running .scr, turn the saver off).
  With -Secure the session is locked once the saver has run: run_command can prevent the next lock,
  but it cannot unlock the current one (that needs the user's password at the device, by design).

  Administrator is only needed once, to register the 'DeviceOnSim' event source (shared with scenario 4).
  Without it hmi_panel still logs to <InstallDir>\hmi_panel.log.
  A domain GPO that sets screen-saver policies overrides these per-user settings.

.EXAMPLE
  .\install.ps1                      # blank screen after 60 s idle, no lock: fully recoverable remotely
  .\install.ps1 -Persist             # same, and it comes back at every logon
  .\install.ps1 -Secure -Persist     # realistic: locks, and comes back at every logon
  .\install.ps1 -Saver C:\Windows\System32\Mystify.scr   # visible pattern instead of black (needs a GPU)
#>
[CmdletBinding()]
param(
    [ValidateRange(30, 3600)][int]$TimeoutSeconds = 60,
    [string]$Saver = (Join-Path $env:WINDIR 'System32\scrnsave.scr'),
    [switch]$Secure,
    [switch]$Persist,
    [switch]$NoHmi,
    [switch]$Fullscreen,
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'DeviceOnSim\ScreenSaver')
)
$ErrorActionPreference = 'Stop'
$TaskPath = '\DeviceOnSim\'
$TaskName = 'DesktopLockPolicy'

foreach ($f in 'hmi_panel.exe', 'desktop_policy.ps1') {
    if (-not (Test-Path (Join-Path $PSScriptRoot $f))) {
        throw "$f not found next to this script.$(if ($f -like '*.exe') { ' Run build.bat first.' })"
    }
}
if (-not (Test-Path $Saver)) { throw "Screen saver not found: $Saver" }
if ([Diagnostics.Process]::GetCurrentProcess().SessionId -eq 0) {
    throw "Run this in the logged-on user's desktop session (session 0 has no screen for a screen saver)."
}

# Event source for hmi_panel's 3201/3202/3203 (needs administrator only to create it).
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
$sourceExists = $false
try { $sourceExists = [Diagnostics.EventLog]::SourceExists('DeviceOnSim') } catch { }
if (-not $sourceExists) {
    if ($admin) {
        New-EventLog -LogName Application -Source 'DeviceOnSim'
        Write-Host "Registered event source DeviceOnSim"
    } else {
        Write-Warning "Event source 'DeviceOnSim' is not registered (needs administrator once). hmi_panel will log to its file only."
    }
}

# 1. Back up the user's own settings, first run only.
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
$backup = Join-Path $InstallDir 'backup.json'
if (-not (Test-Path $backup)) {
    $d = Get-ItemProperty -Path 'HKCU:\Control Panel\Desktop'
    function Get-DesktopValue([string]$Name, $Default) {
        $p = $d.PSObject.Properties[$Name]
        if ($p -and "$($p.Value)" -ne '') { $p.Value } else { $Default }
    }
    [pscustomobject]@{
        Active         = [int](Get-DesktopValue 'ScreenSaveActive' 0)
        TimeoutSeconds = [int](Get-DesktopValue 'ScreenSaveTimeOut' 900)
        Secure         = [int](Get-DesktopValue 'ScreenSaverIsSecure' 0)
        Saver          = [string](Get-DesktopValue 'SCRNSAVE.EXE' '')
        SavedAt        = (Get-Date).ToString('s')
    } | ConvertTo-Json | Set-Content -Path $backup -Encoding UTF8
    Write-Host "Backed up current settings to $backup"
} else {
    Write-Host "Keeping the existing backup $backup (from the first install)"
}

# 2. Install and start the HMI.
Get-Process -Name 'hmi_panel' -ErrorAction SilentlyContinue | Stop-Process -Force
Copy-Item -Path (Join-Path $PSScriptRoot 'hmi_panel.exe') -Destination $InstallDir -Force
Copy-Item -Path (Join-Path $PSScriptRoot 'desktop_policy.ps1') -Destination $InstallDir -Force
$exe = Join-Path $InstallDir 'hmi_panel.exe'
$policy = Join-Path $InstallDir 'desktop_policy.ps1'
$log = Join-Path $InstallDir 'hmi_panel.log'

# 3. Turn the screen saver on for this session.
& $policy -Active 1 -TimeoutSeconds $TimeoutSeconds -Secure ([int]$Secure.IsPresent) -Saver $Saver

# 4. Optional: re-apply at every logon.
if (Get-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath -Confirm:$false
}
if ($Persist) {
    $user = if ($env:USERDOMAIN) { "$env:USERDOMAIN\$env:USERNAME" } else { $env:USERNAME }
    $arguments = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$policy`" " +
                 "-Active 1 -TimeoutSeconds $TimeoutSeconds -Secure $([int]$Secure.IsPresent) -Saver `"$Saver`""
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arguments
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
    try {
        Register-ScheduledTask -TaskName $TaskName -TaskPath $TaskPath `
            -Action $action -Trigger $trigger -Principal $principal -Settings $settings `
            -Description 'Applies the desktop screen-saver lock policy at logon. (DeviceOn MCP PoC scenario 7: remove with uninstall.ps1)' `
            -Force | Out-Null
    } catch {
        throw "Could not register the at-logon task ($($_.Exception.Message)). Re-run from an elevated PowerShell of the SAME user, or drop -Persist."
    }
    Write-Host "Registered task $TaskPath$TaskName (re-applies the settings at every logon of $user)"
}

if (-not $NoHmi) {
    $hmiArgs = @('--log', "`"$log`"")
    if ($Fullscreen) { $hmiArgs += '--fullscreen' }
    Start-Process -FilePath $exe -ArgumentList $hmiArgs
    Write-Host "Started $exe"
}

Write-Host ""
Write-Host "Scenario 7 is armed:"
Write-Host "  screen saver : $Saver after $TimeoutSeconds s idle$(if ($Secure) { ', LOCKS on resume' })"
Write-Host "  comes back   : $(if ($Persist) { "at every logon (task $TaskPath$TaskName)" } else { 'no (settings only)' })"
Write-Host "  HMI log      : $log"
Write-Host "  events       : Application log, source DeviceOnSim, ids 3201 (saver) / 3202 (locked) / 3203 (visible again)"
if ($Secure) {
    Write-Warning "With -Secure the session locks once the saver has run; unlocking needs this user's password at the device."
}
Write-Host "Do not touch the keyboard or mouse now. Restore with: .\uninstall.ps1"
