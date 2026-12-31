#requires -Version 5.1
<#
.SYNOPSIS
  Run seewo-bridge natively on Windows while Docker is not available yet (same code as the container).
.DESCRIPTION
  Settings come from server\.env (ACCESS_KEY, PORT, ALLOW_SEND, PROBE_INTERVAL, LOCAL_BIND).
  The service listens on 127.0.0.1 unless LOCAL_BIND=0.0.0.0 is set in .env (BIND there is for Docker Compose).
  Logs: %LOCALAPPDATA%\SeewoBridge\logs\service.out.log / service.err.log
.EXAMPLE
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\run-local.ps1 -InstallPython
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\run-local.ps1 -Start
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\run-local.ps1 -Status
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\run-local.ps1 -Stop
#>
[CmdletBinding(DefaultParameterSetName = 'Start')]
param(
    [Parameter(ParameterSetName = 'Start')][switch]$Start,
    [Parameter(ParameterSetName = 'Stop', Mandatory = $true)][switch]$Stop,
    [Parameter(ParameterSetName = 'Status', Mandatory = $true)][switch]$Status,
    [Parameter(ParameterSetName = 'InstallPython', Mandatory = $true)][switch]$InstallPython,
    [Parameter(ParameterSetName = 'InstallPython')][string]$PythonZip
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$serverDir = $PSScriptRoot
$bridgeHome = Join-Path $env:LOCALAPPDATA 'SeewoBridge'
$logDir = Join-Path $bridgeHome 'logs'
$pidFile = Join-Path $bridgeHome 'bridge.pid'
$pythonHome = Join-Path $bridgeHome 'python'
$embeddedUrl = 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip'

function Read-DotEnv([string]$Path) {
    $settings = @{}
    if (-not (Test-Path -LiteralPath $Path)) { return $settings }
    foreach ($line in [IO.File]::ReadAllLines($Path)) {
        $text = $line.Trim()
        if (-not $text -or $text.StartsWith('#')) { continue }
        $parts = $text -split '=', 2
        if ($parts.Count -ne 2) { continue }
        $settings[$parts[0].Trim()] = $parts[1].Trim().Trim('"').Trim("'")
    }
    return $settings
}

function Test-Python([string]$Candidate) {
    try {
        $version = & $Candidate -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>$null
        return ($version -and [version]($version -join '') -ge [version]'3.10')
    }
    catch { return $false }
}

function Find-Python {
    # Bundled runtime shipped by the Windows installer: <server>\python\python.exe
    $bundled = Join-Path $PSScriptRoot 'python\python.exe'
    if (Test-Path -LiteralPath $bundled) { return $bundled }
    $onPath = Get-Command python -ErrorAction SilentlyContinue
    if ($onPath -and $onPath.Source -notmatch 'WindowsApps' -and (Test-Python $onPath.Source)) { return $onPath.Source }
    $embedded = Join-Path $pythonHome 'python.exe'
    if (Test-Path -LiteralPath $embedded) { return $embedded }
    throw "No usable Python 3.10+ found. Run this script with -InstallPython first (downloads the embeddable Python from python.org)."
}

function Get-BridgeProcess {
    if (-not (Test-Path -LiteralPath $pidFile)) { return $null }
    $savedId = [int]([IO.File]::ReadAllText($pidFile).Trim())
    $process = Get-CimInstance Win32_Process -Filter "ProcessId=$savedId" -ErrorAction SilentlyContinue
    if ($null -eq $process) { return $null }
    if (-not $process.CommandLine -or $process.CommandLine -notmatch 'seewo_bridge') { return $null }   # id reused by another program
    return $process
}

if ($InstallPython) {
    [void](New-Item -ItemType Directory -Force -Path $pythonHome)
    $zip = $PythonZip
    if (-not $zip) {
        $zip = Join-Path $env:TEMP 'seewo-bridge-python-embed.zip'
        Write-Host "Downloading $embeddedUrl"
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        $ProgressPreference = 'SilentlyContinue'
        Invoke-WebRequest -Uri $embeddedUrl -OutFile $zip -UseBasicParsing -TimeoutSec 600
    }
    Expand-Archive -LiteralPath $zip -DestinationPath $pythonHome -Force
    Write-Host ("Python installed to {0}: {1}" -f $pythonHome, (& (Join-Path $pythonHome 'python.exe') -V))
    exit 0
}

$process = Get-BridgeProcess
if ($Status) {
    if ($process) { Write-Host "seewo-bridge is running (pid $($process.ProcessId)). Logs: $logDir" } else { Write-Host 'seewo-bridge is not running.' }
    exit 0
}
if ($Stop) {
    if ($process) {
        Stop-Process -Id $process.ProcessId -Force
        Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
        Write-Host "seewo-bridge stopped (pid $($process.ProcessId))."
    }
    else { Write-Host 'seewo-bridge is not running.' }
    exit 0
}

$python = Find-Python
$settings = Read-DotEnv (Join-Path $serverDir '.env')
if (-not $settings.ContainsKey('ACCESS_KEY') -or -not $settings['ACCESS_KEY']) {
    Write-Error 'ACCESS_KEY is missing. Copy .env.example to .env (next to this script) and set it.'
    exit 1
}
if ($process) { Write-Host "seewo-bridge is already running (pid $($process.ProcessId))."; exit 0 }

[void](New-Item -ItemType Directory -Force -Path $logDir, (Join-Path $bridgeHome 'data'))
$port = '8787'
if ($settings.ContainsKey('PORT') -and $settings['PORT']) { $port = $settings['PORT'] }
# Native runs bind to loopback by default (no LAN exposure, no firewall prompt);
# set LOCAL_BIND=0.0.0.0 in .env to serve other devices. BIND there is for Docker Compose.
$bind = '127.0.0.1'
if ($settings.ContainsKey('LOCAL_BIND') -and $settings['LOCAL_BIND']) { $bind = $settings['LOCAL_BIND'] }

# Environment for the child process only: saved, set, started, restored.
# (The embeddable Python runs in isolated mode and ignores PYTHONPATH / PYTHON* variables,
# so the application directory and UTF-8 mode are passed on the command line instead.)
$environment = @{
    ACCESS_KEY = $settings['ACCESS_KEY']
    HOST = $bind
    PORT = $port
    DATA_DIR = (Join-Path $bridgeHome 'data')
}
foreach ($name in 'ALLOW_SEND', 'PROBE_INTERVAL', 'SESSION_KEY') {
    $environment[$name] = ''
    if ($settings.ContainsKey($name)) { $environment[$name] = $settings[$name] }
}
$previous = @{}
foreach ($name in $environment.Keys) {
    $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
    [Environment]::SetEnvironmentVariable($name, $environment[$name], 'Process')
}
$appDir = Join-Path $serverDir 'app'
$boot = "import sys, runpy; sys.path.insert(0, sys.argv[1]); runpy.run_module('seewo_bridge', run_name='__main__', alter_sys=True)"
try {
    $arguments = '-X utf8 -B -c "{0}" "{1}"' -f $boot, $appDir
    $started = Start-Process -FilePath $python -ArgumentList $arguments -WorkingDirectory $serverDir -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $logDir 'service.out.log') -RedirectStandardError (Join-Path $logDir 'service.err.log')
}
finally {
    foreach ($name in $previous.Keys) { [Environment]::SetEnvironmentVariable($name, $previous[$name], 'Process') }
}
[IO.File]::WriteAllText($pidFile, [string]$started.Id)
Start-Sleep -Seconds 3
if ($started.HasExited) {
    Get-Content (Join-Path $logDir 'service.err.log') -ErrorAction SilentlyContinue | Select-Object -Last 10 | ForEach-Object { Write-Host $_ -ForegroundColor Red }
    exit 1
}
Write-Host ("seewo-bridge started (pid {0}). Panel: http://127.0.0.1:{1}  Logs: {2}" -f $started.Id, $port, $logDir)
exit 0
