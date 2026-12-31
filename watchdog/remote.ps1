param([Parameter(Mandatory=$true)][ValidateSet('status','restart-bridge','restart-astrbot')][string]$Action)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Security
$base = Join-Path $env:LOCALAPPDATA 'SeewoBridge'
$credFile = Join-Path $base 'watchdog-server-cred.dat'
$plink = Join-Path $base 'bin\plink.exe'
$target = $env:SEEWO_WATCHDOG_SSH_TARGET
$hostkey = $env:SEEWO_WATCHDOG_HOSTKEY
$composeDir = if ($env:SEEWO_WATCHDOG_COMPOSE_DIR) { $env:SEEWO_WATCHDOG_COMPOSE_DIR } else { '/opt/seewo-bridge' }
if (-not $target -or -not $hostkey) {
    throw 'Set SEEWO_WATCHDOG_SSH_TARGET (user@host) and SEEWO_WATCHDOG_HOSTKEY (plink host key fingerprint) first.'
}
$enc = [IO.File]::ReadAllBytes($credFile)
$pw = [Text.Encoding]::UTF8.GetString([Security.Cryptography.ProtectedData]::Unprotect($enc, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser))

$statusScript = @'
sudo -S bash -c 'echo BRIDGE=$(docker inspect seewo-bridge --format "{{.State.Health.Status}}" 2>/dev/null); echo ASTRBOT=$(appcenter-cli status astrbot 2>/dev/null | tr -d "\015" | grep -E "running|stopped" | tail -1); echo PORT6200=$(ss -lntp 2>/dev/null | grep -c ":6200 "); echo WS6200=$(ss -tn state established 2>/dev/null | grep -c ":6200 ")'
'@
$restartBridgeScript = @"
sudo -S bash -c 'cd "$composeDir" && docker compose -f "$composeDir/compose.yaml" up -d && docker compose -f "$composeDir/compose.yaml" restart'
"@
$restartAstrbotScript = @'
sudo -S bash -c 'appcenter-cli stop astrbot >/dev/null 2>&1 || true; for i in $(seq 1 40); do pgrep -f "penv/bin/astrbot run" >/dev/null || break; sleep 1; done; appcenter-cli start astrbot >/dev/null 2>&1'
'@

$script = switch ($Action) {
    'status' { $statusScript }
    'restart-bridge' { $restartBridgeScript }
    'restart-astrbot' { $restartAstrbotScript }
}

$tmp = [IO.Path]::GetTempFileName()
$code = 1
$lines = @()
try {
    [IO.File]::WriteAllText($tmp, $script + "`n", (New-Object Text.UTF8Encoding($false)))
    $ErrorActionPreference = 'Continue'
    $lines = $pw | & $plink -batch -hostkey $hostkey -pw $pw -m $tmp $target 2>$null
    $code = $LASTEXITCODE
} finally {
    Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
}
$lines | ForEach-Object { $_.ToString() }
exit $code
