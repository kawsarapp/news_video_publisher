# One-command Native Windows launcher (Docker Compose PostgreSQL 16 + Redis 7, NO DDEV needed).
$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSScriptRoot
Set-Location $RootDir

# 1. Auto-check prerequisites (Python, FFmpeg, Docker) and offer 1-click winget install
$missing = @()
foreach ($cmd in @("python", "ffmpeg", "docker")) {
    if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) { $missing += $cmd }
}
if ($missing.Count -gt 0) {
    Write-Host "[WARN] Missing required tools: $($missing -join ', ')" -ForegroundColor Yellow
    $ans = Read-Host "Auto-install missing tools now via winget? (Y/n)"
    if ($ans -eq "" -or $ans -match "^[Yy]") {
        & "$PSScriptRoot\install_windows_prereqs.ps1"
        Write-Host "[INFO] Re-run 2_Start_Publisher.bat after Docker Desktop opens." -ForegroundColor Cyan
        exit 0
    }
}

# 2. Create .venv & install Python packages if first run
if (-not (Test-Path ".venv\Scripts\nvp.exe")) {
    Write-Host "[INFO] Running first-time Python setup..." -ForegroundColor Yellow
    & "$PSScriptRoot\setup.ps1"
}

# 3. Auto-launch Docker Desktop if installed but not yet running, then start PostgreSQL 16 + Redis 7
$dockerReady = $false
try {
    docker info *> $null
    if ($LASTEXITCODE -eq 0) { $dockerReady = $true }
} catch {}

if (-not $dockerReady) {
    $dockerExe = "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe"
    if (Test-Path $dockerExe) {
        Write-Host "[INFO] Starting Docker Desktop automatically (waiting up to 60s)..." -ForegroundColor Yellow
        Start-Process $dockerExe
        for ($i = 0; $i -lt 30; $i++) {
            Start-Sleep -Seconds 2
            try {
                docker info *> $null
                if ($LASTEXITCODE -eq 0) { $dockerReady = $true; break }
            } catch {}
        }
    }
}
if (-not $dockerReady) {
    Write-Host "[WARN] Docker Engine is still starting. Open Docker Desktop and re-run 2_Start_Publisher.bat." -ForegroundColor Red
    exit 1
}

Write-Host "[INFO] Starting PostgreSQL 16 + Redis 7 (Docker)..." -ForegroundColor Cyan
docker compose -f docker-compose.windows.yml up -d

# Wait until PostgreSQL is genuinely accepting connections (max 30s)
for ($i = 0; $i -lt 15; $i++) {
    docker exec nvp-postgres pg_isready -U db -d db *> $null
    if ($LASTEXITCODE -eq 0) { break }
    Start-Sleep -Seconds 2
}

# Ensure .env points to fixed Windows Docker Postgres port 5432
if (Test-Path ".env") {
    $envText = Get-Content ".env" -Raw
    $envText = [regex]::Replace($envText, "DATABASE_URL=postgresql\+asyncpg://db:db@127\.0\.0\.1:\d+/db", "DATABASE_URL=postgresql+asyncpg://db:db@127.0.0.1:5432/db")
    Set-Content ".env" -Value $envText -NoNewline
}

.\.venv\Scripts\nvp.exe init-db

# 4. Launch Watcher, Worker, and Local Dashboard (127.0.0.1:8787)
Start-Process -FilePath ".\.venv\Scripts\nvp.exe" -ArgumentList "watch --interval 3" -WorkingDirectory $RootDir -WindowStyle Minimized
Start-Process -FilePath ".\.venv\Scripts\arq.exe" -ArgumentList "publisher.queue.worker.WorkerSettings" -WorkingDirectory $RootDir -WindowStyle Minimized
Start-Process -FilePath ".\.venv\Scripts\nvp.exe" -ArgumentList "dashboard --host 127.0.0.1 --port 8787" -WorkingDirectory $RootDir -WindowStyle Minimized

Start-Sleep -Seconds 2
Write-Host ""
Write-Host "=========================================================" -ForegroundColor Green
Write-Host " News Video Publisher is LIVE at: http://127.0.0.1:8787" -ForegroundColor Green
Write-Host "=========================================================" -ForegroundColor Green
Start-Process "http://127.0.0.1:8787"
