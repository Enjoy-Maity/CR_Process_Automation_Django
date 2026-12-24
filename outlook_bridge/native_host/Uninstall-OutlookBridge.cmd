@echo off
rem Double-click uninstaller for the Outlook Bridge background helper.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall.ps1"
echo.
pause
