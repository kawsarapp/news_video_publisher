# One-command Native Windows setup after cloning from GitHub.
$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSScriptRoot
Set-Location $RootDir

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "[OK] Created .env from .env.example" -ForegroundColor Green
}

foreach ($dir in @("data\inbox", "data\processing", "data\completed", "data\quarantine", "data\logs", "data\backups", "secrets")) {
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
}

if (-not (Test-Path ".venv")) {
    if (Get-Command uv -ErrorAction SilentlyContinue) {
        uv venv .venv
        Write-Host "[OK] Created .venv via uv" -ForegroundColor Green
    } else {
        python -m venv .venv
        Write-Host "[OK] Created .venv via python" -ForegroundColor Green
    }
}

if (Get-Command uv -ErrorAction SilentlyContinue) {
    uv pip install --python .venv\Scripts\python.exe -e ".[dev]"
} else {
    .\.venv\Scripts\python.exe -m pip install --upgrade pip
    .\.venv\Scripts\python.exe -m pip install -e ".[dev]"
}

Write-Host ""
Write-Host "Setup complete! Next step:" -ForegroundColor Cyan
Write-Host "  .\scripts\start_windows.ps1"
