@echo off
REM Step 3: Double-click to cleanly stop all News Video Publisher services on Windows.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'nvp|publisher\.queue\.worker' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; docker compose -f docker-compose.windows.yml stop; Write-Host '[OK] News Video Publisher stopped cleanly.' -ForegroundColor Green"
pause
