#requires -Version 5.1
<#
.SYNOPSIS
  Builds the Windows installer (SeewoBridge-Setup-<version>.exe) with Inno Setup.
.DESCRIPTION
  1. Copies the sanitized server, win-login, tools and docs into installer\payload.
  2. Prepares the embedded Python 3.12 runtime (reuses %LOCALAPPDATA%\SeewoBridge\python,
     an existing -PythonZip, or downloads python-3.12.10-embed-amd64.zip).
  3. Compiles installer\SeewoBridge.iss with ISCC.exe.
.PARAMETER Iscc
  Path to Inno Setup's ISCC.exe (default: searches PATH and common install dirs).
.PARAMETER PythonZip
  Optional path to python-3.12.10-embed-amd64.zip.
.EXAMPLE
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\installer\build-installer.ps1
#>
param(
    [string]$Iscc,
    [string]$PythonZip
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$installerDir = $PSScriptRoot
$repoRoot = Split-Path -Parent $installerDir
$payload = Join-Path $installerDir 'payload'

function Copy-Tree([string]$From, [string]$To) {
    [void](New-Item -ItemType Directory -Force -Path $To)
    Copy-Item -Path (Join-Path $From '*') -Destination $To -Recurse -Force
}

Write-Host 'Preparing payload...'
if (Test-Path -LiteralPath $payload) { Remove-Item -LiteralPath $payload -Recurse -Force }
[void](New-Item -ItemType Directory -Force -Path $payload)

Copy-Tree (Join-Path $repoRoot 'server\app') (Join-Path $payload 'server\app')
Copy-Item -LiteralPath (Join-Path $repoRoot 'server\run-local.ps1') -Destination (Join-Path $payload 'server') -Force
Copy-Item -LiteralPath (Join-Path $repoRoot 'server\.env.example') -Destination (Join-Path $payload 'server') -Force
Copy-Tree (Join-Path $repoRoot 'win-login') (Join-Path $payload 'win-login')
[void](New-Item -ItemType Directory -Force -Path (Join-Path $payload 'tools'))
Copy-Item -LiteralPath (Join-Path $repoRoot 'tools\WxaStorage.ps1') -Destination (Join-Path $payload 'tools') -Force
Copy-Item -LiteralPath (Join-Path $repoRoot 'README.md') -Destination (Join-Path $payload 'README.md') -Force
# Never ship Python caches or local secrets.
Get-ChildItem -LiteralPath $payload -Recurse -Directory -Filter '__pycache__' -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force

# Embedded Python runtime
$pyDest = Join-Path $payload 'python'
$localPy = Join-Path $env:LOCALAPPDATA 'SeewoBridge\python'
if (Test-Path -LiteralPath (Join-Path $localPy 'python.exe')) {
    Write-Host "Copying embedded Python from $localPy"
    Copy-Tree $localPy $pyDest
}
else {
    if (-not $PythonZip) { $PythonZip = Join-Path $env:TEMP 'python-3.12.10-embed-amd64.zip' }
    if (-not (Test-Path -LiteralPath $PythonZip)) {
        $url = 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip'
        Write-Host "Downloading $url"
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        $ProgressPreference = 'SilentlyContinue'
        Invoke-WebRequest -Uri $url -OutFile $PythonZip -UseBasicParsing -TimeoutSec 600
    }
    Expand-Archive -LiteralPath $PythonZip -DestinationPath $pyDest -Force
}
if (-not (Test-Path -LiteralPath (Join-Path $pyDest 'python.exe'))) { throw 'embedded python.exe missing in payload\python' }

if (-not $Iscc) {
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 7\ISCC.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe'),
        'C:\Program Files (x86)\Inno Setup 6\ISCC.exe',
        'C:\Program Files\Inno Setup 7\ISCC.exe',
        'C:\Program Files\Inno Setup 6\ISCC.exe'
    )
    foreach ($c in $candidates) { if (Test-Path -LiteralPath $c) { $Iscc = $c; break } }
    if (-not $Iscc) {
        $cmd = Get-Command ISCC.exe -ErrorAction SilentlyContinue
        if ($cmd) { $Iscc = $cmd.Source }
    }
}
if (-not $Iscc -or -not (Test-Path -LiteralPath $Iscc)) {
    throw 'ISCC.exe (Inno Setup) not found. Install Inno Setup 6/7 or pass -Iscc <path>.'
}

Write-Host "Compiling with $Iscc ..."
Push-Location $installerDir
try {
    & $Iscc '/Q' (Join-Path $installerDir 'SeewoBridge.iss')
    if ($LASTEXITCODE -ne 0) { throw "ISCC failed with exit code $LASTEXITCODE" }
} finally { Pop-Location }

$out = Get-ChildItem -LiteralPath (Join-Path $installerDir 'dist') -Filter 'SeewoBridge-Setup-*.exe' | Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $out) { throw 'installer output not found under installer\dist' }
Write-Host ("Built: {0} ({1:N0} bytes)" -f $out.FullName, $out.Length)
