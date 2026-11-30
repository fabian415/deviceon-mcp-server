<#
.SYNOPSIS
  Sets the current user's screen-saver settings AND applies them to the running session.

.DESCRIPTION
  Writes HKCU:\Control Panel\Desktop through SystemParametersInfo(SPIF_UPDATEINIFILE | SPIF_SENDCHANGE).
  Writing the registry alone is not enough: the session keeps using the old values until the next
  logon. (That is also the trap in this scenario: a fix that only edits the registry "looks" done.)

  Must run in the user's own desktop session. Run as SYSTEM it would change SYSTEM's settings.
  Used by install.ps1, uninstall.ps1 and the optional at-logon task \DeviceOnSim\DesktopLockPolicy.

.EXAMPLE
  .\desktop_policy.ps1 -Active 1 -TimeoutSeconds 60 -Secure 1 -Saver C:\Windows\System32\scrnsave.scr
  .\desktop_policy.ps1 -Active 0
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][ValidateRange(0, 1)][int]$Active,
    [ValidateRange(1, 86400)][int]$TimeoutSeconds = 900,
    [ValidateRange(0, 1)][int]$Secure = 0,
    [string]$Saver   # omit = leave as is, '' = remove
)
$ErrorActionPreference = 'Stop'

Add-Type -Namespace DeviceOnSim -Name Spi -MemberDefinition @'
[DllImport("user32.dll", EntryPoint = "SystemParametersInfo", SetLastError = true)]
public static extern bool Set(uint action, uint uiParam, IntPtr pvParam, uint flags);
[DllImport("user32.dll", EntryPoint = "SystemParametersInfo", SetLastError = true)]
public static extern bool Get(uint action, uint uiParam, ref int pvParam, uint flags);
'@

$SPI_GETSCREENSAVETIMEOUT = 0x000E; $SPI_SETSCREENSAVETIMEOUT = 0x000F
$SPI_GETSCREENSAVEACTIVE  = 0x0010; $SPI_SETSCREENSAVEACTIVE  = 0x0011
$SPI_GETSCREENSAVESECURE  = 0x0076; $SPI_SETSCREENSAVESECURE  = 0x0077
$SPIF = 3   # SPIF_UPDATEINIFILE | SPIF_SENDCHANGE
$key = 'HKCU:\Control Panel\Desktop'

function Set-Spi([uint32]$Action, [uint32]$Value) {
    if (-not [DeviceOnSim.Spi]::Set($Action, $Value, [IntPtr]::Zero, $SPIF)) {
        throw ('SystemParametersInfo(0x{0:X4}) failed: Win32 error {1}' -f $Action, [Runtime.InteropServices.Marshal]::GetLastWin32Error())
    }
}
function Get-Spi([uint32]$Action) {
    $v = 0
    [void][DeviceOnSim.Spi]::Get($Action, 0, [ref]$v, 0)
    $v
}

# SCRNSAVE.EXE has no SPI call; Windows reads it from the registry each time the saver starts.
if ($PSBoundParameters.ContainsKey('Saver')) {
    if ($Saver) { Set-ItemProperty -Path $key -Name 'SCRNSAVE.EXE' -Value $Saver }
    else { Remove-ItemProperty -Path $key -Name 'SCRNSAVE.EXE' -ErrorAction SilentlyContinue }
}

if ($Active -eq 0) { Set-Spi $SPI_SETSCREENSAVEACTIVE 0 }   # off first, so nothing triggers mid-change
Set-Spi $SPI_SETSCREENSAVETIMEOUT $TimeoutSeconds
Set-Spi $SPI_SETSCREENSAVESECURE $Secure
if ($Active -eq 1) { Set-Spi $SPI_SETSCREENSAVEACTIVE 1 }

$saverNow = (Get-ItemProperty -Path $key -Name 'SCRNSAVE.EXE' -ErrorAction SilentlyContinue).'SCRNSAVE.EXE'
Write-Host ('Screen saver now: active={0} timeout={1}s secure={2} saver={3}' -f `
    (Get-Spi $SPI_GETSCREENSAVEACTIVE), (Get-Spi $SPI_GETSCREENSAVETIMEOUT), (Get-Spi $SPI_GETSCREENSAVESECURE),
    $(if ($saverNow) { $saverNow } else { '(none)' }))
