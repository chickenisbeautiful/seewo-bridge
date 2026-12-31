#requires -Version 5.1
<#
.SYNOPSIS
  Uninstall step for the SeewoBridge Windows installer.
.DESCRIPTION
  Stops the local seewo-bridge server and tray login tool, then removes the
  per-user runtime folder %LOCALAPPDATA%\SeewoBridge (session, config, logs).
#>
param([string]$Root = '')
$ErrorActionPreference = 'SilentlyContinue'
$bridgeHome = Join-Path $env:LOCALAPPDATA 'SeewoBridge'

# Stop the server through its own pid file / script.
if ($Root) {
    $runLocal = Join-Path $Root 'server\run-local.ps1'
    if (Test-Path -LiteralPath $runLocal) {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $runLocal -Stop *> $null
    }
}
$pidFile = Join-Path $bridgeHome 'bridge.pid'
if (Test-Path -LiteralPath $pidFile) {
    try {
        $serviceId = [int]([IO.File]::ReadAllText($pidFile).Trim())
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId=$serviceId" -ErrorAction SilentlyContinue
        if ($proc -and $proc.CommandLine -and $proc.CommandLine -match 'seewo_bridge') {
            Stop-Process -Id $serviceId -Force -ErrorAction SilentlyContinue
        }
    } catch { }
}

# Stop the tray login tool (script name matches only).
$old = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    $_.ProcessId -ne $PID -and $_.CommandLine -and
    ($_.CommandLine -match 'SeewoLogin\.ps1' -or $_.CommandLine -match 'Start-SeewoLogin\.cmd') -and
    $_.Name -match 'powershell|cmd|wscript'
})
foreach ($proc in $old) {
    try { Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue } catch { }
}

# Startup shortcuts this installer may have created.
$startup = [Environment]::GetFolderPath('Startup')
foreach ($name in 'SeewoBridge Service.lnk', 'SeewoBridge Login.lnk', 'SeewoLogin.lnk') {
    Remove-Item -LiteralPath (Join-Path $startup $name) -Force -ErrorAction SilentlyContinue
}

Start-Sleep -Milliseconds 400
Remove-Item -LiteralPath $bridgeHome -Recurse -Force -ErrorAction SilentlyContinue
exit 0
