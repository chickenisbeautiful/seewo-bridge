#requires -Version 5.1
<#
.SYNOPSIS
  Start the Seewo login tool automatically at sign-in (shortcut in the Startup folder).
.EXAMPLE
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Install-Autostart.ps1
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Install-Autostart.ps1 -Remove
#>
[CmdletBinding()]
param([switch]$Remove)

$configPath = Join-Path $env:LOCALAPPDATA 'SeewoBridge\login-tool.json'
$launcher = Join-Path $PSScriptRoot 'Start-SeewoLogin.cmd'
$shortcutPath = Join-Path ([Environment]::GetFolderPath('Startup')) 'SeewoLogin.lnk'

if ($Remove) {
    if (Test-Path -LiteralPath $shortcutPath) { Remove-Item -LiteralPath $shortcutPath -Force }
    Write-Host 'Autostart removed.'
    exit 0
}
if (-not (Test-Path -LiteralPath $configPath)) {
    Write-Error 'The login tool is not configured yet. Run SeewoLogin.ps1 -Configure first.'
    exit 1
}
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = $launcher
$shortcut.WorkingDirectory = $PSScriptRoot
$shortcut.WindowStyle = 7   # minimized
$shortcut.Description = 'Seewo bridge login tool'
$shortcut.Save()
Write-Host "Autostart shortcut created: $shortcutPath"
