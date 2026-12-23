@echo off
REM Step 1: Powerful 1-click Windows 10/11 Auto-Installer with automatic Admin (UAC) elevation.
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo [INFO] Requesting Administrator permission to install tools cleanly...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-ChildItem -Path '%~dp0' -Recurse -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install_windows_prereqs.ps1"
pause
