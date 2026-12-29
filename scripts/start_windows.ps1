# Powerful 1-Click Native Windows Launcher (Conflict-Free Port 54332, Auto-Unblock, Auto-Docker, Full Log).
$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSScriptRoot
Set-Location $RootDir

# Force UTF-8 globally across all Windows Python child processes (prevents Bangla cp1252 crashes)
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUNBUFFERED = "1"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$LogDir = Join-Path $RootDir "data\logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$LogFile = Join-Path $LogDir "windows_start.log"
try { Start-Transcript -Path $LogFile -Append | Out-Null } catch {}

# Unblock scripts & refresh PATH from registry
Get-ChildItem -Path $RootDir -Recurse -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue
$machinePath = [System.Environment]::GetEnvironmentVariable("Path", "Machine")
$userPath = [System.Environment]::GetEnvironmentVariable("Path", "User")
$extra = @(
    "$env:LOCALAPPDATA\Programs\Python\Python312",
    "$env:USERPROFILE\.local\bin",
    "$env:LOCALAPPDATA\Microsoft\WinGet\Links",
    "$env:ProgramFiles\Docker\Docker\resources\bin"
) | Where-Object { Test-Path $_ }
$env:Path = ($machinePath, $userPath, ($extra -join ";")) -join ";"

# 1. Auto-check prerequisites
$missing = @()
foreach ($cmd in @("ffmpeg", "docker")) {
    if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) { $missing += $cmd }
}
if (-not (Test-Path ".venv\Scripts\nvp.exe")) {
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pyCmd -or $pyCmd.Source -like "*WindowsApps*") { $missing += "python" }
}
if ($missing.Count -gt 0) {
    Write-Host "[WARN] Missing tools: $($missing -join ', '). Launching auto-installer..." -ForegroundColor Yellow
    Start-Process -FilePath (Join-Path $RootDir "1_Install_Windows_Tools.bat") -Verb RunAs -Wait
    exit 0
}

# 2. Ensure Python .venv & dependencies exist
if (-not (Test-Path ".venv\Scripts\nvp.exe")) {
    Write-Host "[INFO] Running first-time Python setup..." -ForegroundColor Yellow
    & "$PSScriptRoot\setup.ps1"
}

# 3. Auto-launch Docker Desktop if not yet running (wait up to 90s)
$dockerReady = $false
try { docker info *> $null; if ($LASTEXITCODE -eq 0) { $dockerReady = $true } } catch {}

if (-not $dockerReady) {
    $dockerExe = "$env:ProgramFiles\Docker\Docker\Docker Desktop.exe"
    if (Test-Path $dockerExe) {
        Write-Host "[INFO] Starting Docker Desktop automatically (waiting up to 90s)..." -ForegroundColor Yellow
        Start-Process $dockerExe
        for ($i = 0; $i -lt 45; $i++) {
            Start-Sleep -Seconds 2
            try { docker info *> $null; if ($LASTEXITCODE -eq 0) { $dockerReady = $true; break } } catch {}
        }
    }
}
if (-not $dockerReady) {
    Write-Host "[ERROR] Docker Engine is not ready. Open Docker Desktop, wait until 'Engine running', then re-run 2_Start_Publisher.bat." -ForegroundColor Red
    try { Stop-Transcript | Out-Null } catch {}
    exit 1
}

# 4. Start PostgreSQL 16 (conflict-free port 54332) + Redis 7 (6379)
Write-Host "[INFO] Starting PostgreSQL 16 (127.0.0.1:54332) + Redis 7 (127.0.0.1:6379)..." -ForegroundColor Cyan
docker compose -f docker-compose.windows.yml up -d

for ($i = 0; $i -lt 20; $i++) {
    docker exec nvp-postgres pg_isready -U db -d db *> $null
    if ($LASTEXITCODE -eq 0) { break }
    Start-Sleep -Seconds 2
}

# Sync DATABASE_URL to conflict-free port 54332
if (Test-Path ".env") {
    $envText = Get-Content ".env" -Raw
    $envText = [regex]::Replace($envText, "DATABASE_URL=postgresql\+asyncpg://db:db@127\.0\.0\.1:\d+/db", "DATABASE_URL=postgresql+asyncpg://db:db@127.0.0.1:54332/db")
    Set-Content ".env" -Value $envText -NoNewline
}

.\.venv\Scripts\nvp.exe init-db

# 5. Stop any old duplicate local publisher processes before launching fresh
Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -match "nvp.*(watch|dashboard)|publisher\.queue\.worker"
} | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}

# 6. Launch Watcher, Worker, and Local Dashboard
Start-Process -FilePath ".\.venv\Scripts\nvp.exe" -ArgumentList "watch --interval 30" -WorkingDirectory $RootDir -WindowStyle Minimized
Start-Process -FilePath ".\.venv\Scripts\arq.exe" -ArgumentList "publisher.queue.worker.WorkerSettings" -WorkingDirectory $RootDir -WindowStyle Minimized
Start-Process -FilePath ".\.venv\Scripts\nvp.exe" -ArgumentList "dashboard --host 127.0.0.1 --port 8787" -WorkingDirectory $RootDir -WindowStyle Minimized

Start-Sleep -Seconds 3
Write-Host ""
Write-Host "=================================================================" -ForegroundColor Green
Write-Host " News Video Publisher is LIVE at: http://127.0.0.1:8787" -ForegroundColor Green
Write-Host " Log saved to: $LogFile" -ForegroundColor Cyan
Write-Host "=================================================================" -ForegroundColor Green
Start-Process "http://127.0.0.1:8787"

try { Stop-Transcript | Out-Null } catch {}
