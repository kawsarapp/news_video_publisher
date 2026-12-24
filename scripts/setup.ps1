# Hardened Native Windows Python environment setup (ignores fake WindowsApps python stub).
$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSScriptRoot
Set-Location $RootDir
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

function Refresh-EnvPath {
    $machinePath = [System.Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [System.Environment]::GetEnvironmentVariable("Path", "User")
    $extra = @(
        "$env:LOCALAPPDATA\Programs\Python\Python312",
        "$env:LOCALAPPDATA\Programs\Python\Python312\Scripts",
        "$env:USERPROFILE\.local\bin",
        "$env:LOCALAPPDATA\Microsoft\WinGet\Links"
    ) | Where-Object { Test-Path $_ }
    $env:Path = ($machinePath, $userPath, ($extra -join ";")) -join ";"
}

function Find-RealPython {
    foreach ($c in @(
        "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
        "C:\Python312\python.exe",
        "C:\Python311\python.exe"
    )) {
        if (Test-Path $c) { return $c }
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notlike "*WindowsApps*") { return $cmd.Source }
    throw "Real Python 3.11+ not found. Please run 1_Install_Windows_Tools.bat first."
}

Refresh-EnvPath

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "[OK] Created .env from .env.example" -ForegroundColor Green
}

foreach ($dir in @(
    "data\inbox", "data\processing", "data\completed", "data\quarantine",
    "data\logs", "data\backups", "data\thumbnails", "data\fonts", "data\templates",
    "secrets\accounts"
)) {
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
}

$pyExe = Find-RealPython
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    if (Get-Command uv -ErrorAction SilentlyContinue) {
        uv venv .venv --python "$pyExe"
        Write-Host "[OK] Created .venv via uv ($pyExe)" -ForegroundColor Green
    } else {
        & "$pyExe" -m venv .venv
        Write-Host "[OK] Created .venv via $pyExe" -ForegroundColor Green
    }
}

if (Get-Command uv -ErrorAction SilentlyContinue) {
    uv pip install --python .venv\Scripts\python.exe -e ".[dev]"
} else {
    .\.venv\Scripts\python.exe -m pip install --upgrade pip
    .\.venv\Scripts\python.exe -m pip install -e ".[dev]"
}

Write-Host "[OK] Python environment ready!" -ForegroundColor Green
