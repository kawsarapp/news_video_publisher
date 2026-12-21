@echo off
REM Double-click to auto-install Python 3.12, uv, FFmpeg, Docker Desktop, and DDEV on Windows.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install_windows_prereqs.ps1"
pause
