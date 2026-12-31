#requires -Version 5.1
<#
.SYNOPSIS
  Opens the local seewo-bridge web panel, starting the service first if needed.
  The access key is passed in the URL fragment (#key=...) so it is never sent
  in an HTTP request or server log.
#>
param([string]$Root = (Split-Path -Parent $PSScriptRoot))
$ErrorActionPreference = 'SilentlyContinue'
$serverDir = Join-Path $Root 'server'
$envPath = Join-Path $serverDir '.env'
$runLocal = Join-Path $serverDir 'run-local.ps1'

$settings = @{}
if (Test-Path -LiteralPath $envPath) {
    foreach ($line in [IO.File]::ReadAllLines($envPath)) {
        $text = $line.Trim()
        if (-not $text -or $text.StartsWith('#')) { continue }
        $parts = $text -split '=', 2
        if ($parts.Count -eq 2) { $settings[$parts[0].Trim()] = $parts[1].Trim().Trim('"').Trim("'") }
    }
}
$key = ''
if ($settings.ContainsKey('ACCESS_KEY')) { $key = [string]$settings['ACCESS_KEY'] }
$port = '8787'
if ($settings.ContainsKey('PORT') -and $settings['PORT']) { $port = [string]$settings['PORT'] }

if (Test-Path -LiteralPath $runLocal) {
    # Detached start so the server process does not hold any pipe of this helper.
    $runArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden', '-File', ('"' + $runLocal + '"'), '-Start')
    Start-Process -FilePath 'powershell.exe' -ArgumentList $runArgs -WindowStyle Hidden | Out-Null
    for ($i = 0; $i -lt 20; $i++) {
        try {
            $resp = Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:$port/healthz" -TimeoutSec 2
            if ($resp.StatusCode -eq 200) { break }
        } catch { }
        Start-Sleep -Milliseconds 500
    }
}

$url = "http://127.0.0.1:$port/"
if ($key) { $url = $url + '#key=' + $key }
Start-Process $url
