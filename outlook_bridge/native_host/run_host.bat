@echo off
REM Portable launcher for native messaging host com.example.outlook_draft_helper.
REM For normal installs run install.ps1: it writes a configured launcher with an
REM absolute Python + script path into %LOCALAPPDATA%\OutlookBridge (or -InstallDir).
REM When launching this checked-in script directly, set OUTLOOK_BRIDGE_PYTHON to a
REM Python with pywin32 installed, or rely on python.exe on PATH.
setlocal
set "PYTHON_EXE=%OUTLOOK_BRIDGE_PYTHON%"
if "%PYTHON_EXE%"=="" set "PYTHON_EXE=python"
"%PYTHON_EXE%" -u "%~dp0native_host.py"
