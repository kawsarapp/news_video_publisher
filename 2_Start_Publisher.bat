@echo off
REM Step 2: Double-click to start PostgreSQL, Redis, Watcher, Worker, and open the Live Dashboard.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start_windows.ps1"
pause
