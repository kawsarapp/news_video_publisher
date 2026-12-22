@echo off
REM Step 1: Double-click once to auto-install Python 3.12, uv, FFmpeg, and Docker Desktop on Windows 10/11.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install_windows_prereqs.ps1"
pause
