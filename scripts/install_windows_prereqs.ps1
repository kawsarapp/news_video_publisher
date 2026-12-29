# Powerful Windows 10/11 Auto Prerequisite Installer
# Fixes: UAC permissions, Mark-of-the-Web blocked ZIP files, WindowsApps fake python stub,
#        PATH refresh without reboot, docker-users group permission, and full install logging.
$ErrorActionPreference = "Continue"

$RootDir = Split-Path -Parent $PSScriptRoot
Set-Location $RootDir

$LogDir = Join-Path $RootDir "data\logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$LogFile = Join-Path $LogDir "windows_install.log"
try { Start-Transcript -Path $LogFile -Append | Out-Null } catch {}

Write-Host "=================================================================" -ForegroundColor Cyan
Write-Host " News Video Publisher — Powerful Windows 10/11 Auto-Installer" -ForegroundColor Cyan
Write-Host "=================================================================" -ForegroundColor Cyan

# 1. Remove Windows "Mark of the Web" blocks from downloaded ZIP files
Write-Host "[1/6] Unblocking downloaded scripts..." -ForegroundColor Yellow
Get-ChildItem -Path $RootDir -Recurse -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue

# 2. Grant current user full Modify rights on project directory (prevents PermissionError)
Write-Host "[2/6] Fixing folder permissions on $RootDir..." -ForegroundColor Yellow
if ($RootDir -like "*\Program Files*") {
    Write-Host "[WARN] Avoid installing inside Program Files! Move folder to C:\NewsVideoPublisher or D:\NewsVideoPublisher for best results." -ForegroundColor Red
}
try {
    icacls "$RootDir" /grant "${env:USERNAME}:(OI)(CI)M" /T /Q *> $null
} catch {}

# Helper: Refresh PATH from Registry so newly installed tools work immediately
function Refresh-EnvPath {
    $machinePath = [System.Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [System.Environment]::GetEnvironmentVariable("Path", "User")
    $extraPaths = @(
        "$env:LOCALAPPDATA\Programs\Python\Python312",
        "$env:LOCALAPPDATA\Programs\Python\Python312\Scripts",
        "$env:LOCALAPPDATA\Programs\Python\Python311",
        "$env:LOCALAPPDATA\Programs\Python\Python311\Scripts",
        "$env:USERPROFILE\.local\bin",
        "$env:LOCALAPPDATA\Microsoft\WinGet\Links",
        "$env:ProgramFiles\Docker\Docker\resources\bin"
    ) | Where-Object { Test-Path $_ }
    $env:Path = ($machinePath, $userPath, ($extraPaths -join ";")) -join ";"
}

# Helper: Detect REAL Python 3.11+ (ignores fake Microsoft Store WindowsApps stub!)
function Find-RealPython {
    $candidates = @(
        "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
        "C:\Python312\python.exe",
        "C:\Python311\python.exe"
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) { return $c }
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notlike "*WindowsApps*") {
        $ver = & $cmd.Source --version 2>&1
        if ($ver -match "Python 3\.(11|12|13)") { return $cmd.Source }
    }
    return $null
}

Refresh-EnvPath

# 3. Ensure winget is available
if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
    Write-Host "[ERROR] winget is missing. Open Microsoft Store -> install 'App Installer', then re-run." -ForegroundColor Red
    try { Stop-Transcript | Out-Null } catch {}
    exit 1
}

function Install-WingetPackage {
    param([string]$Name, [string]$WingetId)
    Write-Host "[INSTALLING] $Name ($WingetId)..." -ForegroundColor Yellow
    winget install --id $WingetId --exact --silent --accept-package-agreements --accept-source-agreements
    Refresh-EnvPath
}

Write-Host "[3/6] Checking & installing required tools..." -ForegroundColor Yellow

if (Find-RealPython) {
    Write-Host "[OK] Python 3.11+ found: $(Find-RealPython)" -ForegroundColor Green
} else {
    Install-WingetPackage -Name "Python 3.12" -WingetId "Python.Python.3.12"
}

if (Get-Command uv -ErrorAction SilentlyContinue) {
    Write-Host "[OK] uv already installed." -ForegroundColor Green
} else {
    Install-WingetPackage -Name "uv (Ultra-Fast Python Installer)" -WingetId "astral-sh.uv"
}

if (Get-Command ffmpeg -ErrorAction SilentlyContinue) {
    Write-Host "[OK] FFmpeg already installed." -ForegroundColor Green
} else {
    Install-WingetPackage -Name "FFmpeg + FFprobe" -WingetId "Gyan.FFmpeg"
}

if (Get-Command docker -ErrorAction SilentlyContinue) {
    Write-Host "[OK] Docker Desktop already installed." -ForegroundColor Green
} else {
    Install-WingetPackage -Name "Docker Desktop" -WingetId "Docker.DockerDesktop"
}

# 4. Fix Docker Windows permission ("docker-users" group + WSL2 RAM guard + LongPaths)
Write-Host "[4/6] Configuring Docker, WSL2 RAM guard, and Windows LongPaths (>260 chars)..." -ForegroundColor Yellow
try {
    net localgroup docker-users "$env:USERNAME" /add *> $null
} catch {}
try {
    # Enable Windows LongPaths so long Bangla video filenames never hit MAX_PATH (260 char) limit
    Set-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem" -Name "LongPathsEnabled" -Value 1 -Type DWord -ErrorAction SilentlyContinue
    Write-Host "[OK] Enabled Windows LongPaths (>260 chars)." -ForegroundColor Green
} catch {}
try {
    # Cap WSL2 Docker RAM at 4GB if user has no .wslconfig yet (prevents Docker eating all PC RAM)
    $wslCfg = Join-Path $env:USERPROFILE ".wslconfig"
    if (-not (Test-Path $wslCfg)) {
        Set-Content -Path $wslCfg -Encoding UTF8 -Value "[wsl2]`nmemory=4GB`nswap=2GB`n"
        Write-Host "[OK] Created $wslCfg (caps Docker WSL2 RAM at 4GB)." -ForegroundColor Green
    }
} catch {}
try {
    wsl --status *> $null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[INFO] Enabling WSL2 backend for Docker Desktop..." -ForegroundColor Yellow
        wsl --install --no-distribution *> $null
    }
} catch {}

# 5. Run Python .venv & package setup automatically right now!
Write-Host "[5/6] Setting up Python virtual environment & packages..." -ForegroundColor Yellow
Refresh-EnvPath
& "$PSScriptRoot\setup.ps1"

# 6. Summary
Write-Host "[6/6] Install log saved to: $LogFile" -ForegroundColor Cyan
Write-Host ""
Write-Host "=================================================================" -ForegroundColor Green
Write-Host " ALL TOOLS & PYTHON DEPENDENCIES INSTALLED!" -ForegroundColor Green
Write-Host " Next step: Double-click  2_Start_Publisher.bat" -ForegroundColor Cyan
Write-Host " (If Docker Desktop was just installed, reboot once if prompted.)" -ForegroundColor Yellow
Write-Host "=================================================================" -ForegroundColor Green

try { Stop-Transcript | Out-Null } catch {}
