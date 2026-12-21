# One-command Native Windows launcher: starts DDEV, syncs DB port, migrates DB, starts all services.
$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSScriptRoot
Set-Location $RootDir

# Auto-check prerequisites and offer 1-click winget install if anything is missing
$missing = @()
foreach ($cmd in @("python", "ffmpeg", "docker", "ddev")) {
    if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) { $missing += $cmd }
}
if ($missing.Count -gt 0) {
    Write-Host "[WARN] Missing required tools: $($missing -join ', ')" -ForegroundColor Yellow
    $ans = Read-Host "Auto-install missing tools now via winget? (Y/n)"
    if ($ans -eq "" -or $ans -match "^[Yy]") {
        & "$PSScriptRoot\install_windows_prereqs.ps1"
        Write-Host "[INFO] Please close and re-run start_windows.bat after tools finish installing." -ForegroundColor Cyan
        exit 0
    }
}

if (-not (Test-Path ".venv\Scripts\nvp.exe")) {
    Write-Host "[INFO] Running first-time setup..." -ForegroundColor Yellow
    & "$PSScriptRoot\setup.ps1"
}

if (Get-Command ddev -ErrorAction SilentlyContinue) {
    Write-Host "[INFO] Starting DDEV (PostgreSQL 16 + Redis 7)..." -ForegroundColor Cyan
    ddev start
    $desc = ddev describe | Out-String
    if ($desc -match "db:5432\s*->\s*127\.0\.0\.1:(\d+)") {
        $pgPort = $Matches[1]
        $envText = Get-Content ".env" -Raw
        $envText = [regex]::Replace($envText, "DATABASE_URL=postgresql\+asyncpg://db:db@127\.0\.0\.1:\d+/db", "DATABASE_URL=postgresql+asyncpg://db:db@127.0.0.1:$pgPort/db")
        Set-Content ".env" -Value $envText -NoNewline
        Write-Host "[OK] Synced PostgreSQL port 127.0.0.1:$pgPort into .env" -ForegroundColor Green
    }
}

.\.venv\Scripts\nvp.exe init-db

Start-Process -FilePath ".\.venv\Scripts\nvp.exe" -ArgumentList "watch --interval 3" -WorkingDirectory $RootDir -WindowStyle Minimized
Start-Process -FilePath ".\.venv\Scripts\arq.exe" -ArgumentList "publisher.queue.worker.WorkerSettings" -WorkingDirectory $RootDir -WindowStyle Minimized
Start-Process -FilePath ".\.venv\Scripts\nvp.exe" -ArgumentList "dashboard --host 127.0.0.1 --port 8787" -WorkingDirectory $RootDir -WindowStyle Minimized

Start-Sleep -Seconds 2
Write-Host "[OK] News Video Publisher is live at http://127.0.0.1:8787" -ForegroundColor Green
Start-Process "http://127.0.0.1:8787"
