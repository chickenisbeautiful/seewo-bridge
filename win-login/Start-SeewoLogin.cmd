@echo off
rem Start the Seewo login tool hidden in the notification area.
rem (ASCII only on purpose: cmd.exe reads .cmd files in the OEM code page.)
powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0SeewoLogin.ps1"
