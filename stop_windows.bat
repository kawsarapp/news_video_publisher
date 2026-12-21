@echo off
REM Double-click to stop all local News Video Publisher background processes on Windows.
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'nvp|publisher\.queue\.worker' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; Write-Host '[OK] Stopped News Video Publisher processes.' -ForegroundColor Green"
pause
