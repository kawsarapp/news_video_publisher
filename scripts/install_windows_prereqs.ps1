# Automatic prerequisite installer for Windows 10/11 using built-in winget.
$ErrorActionPreference = "Continue"

Write-Host "=========================================================" -ForegroundColor Cyan
Write-Host " News Video Publisher — Windows Auto Prerequisite Installer" -ForegroundColor Cyan
Write-Host "=========================================================" -ForegroundColor Cyan

if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
    Write-Host "[ERROR] winget is not available on this Windows version." -ForegroundColor Red
    Write-Host "Install App Installer from Microsoft Store, then re-run this script." -ForegroundColor Yellow
    exit 1
}

function Ensure-Tool {
    param(
        [string]$Name,
        [string]$Cmd,
        [string]$WingetId
    )
    if (Get-Command $Cmd -ErrorAction SilentlyContinue) {
        Write-Host "[OK] $Name is already installed." -ForegroundColor Green
    } else {
        Write-Host "[INSTALLING] $Name ($WingetId)..." -ForegroundColor Yellow
        winget install --id $WingetId --exact --accept-package-agreements --accept-source-agreements
    }
}

Ensure-Tool -Name "Python 3.12"    -Cmd "python"  -WingetId "Python.Python.3.12"
Ensure-Tool -Name "uv (Fast Pip)"  -Cmd "uv"      -WingetId "astral-sh.uv"
Ensure-Tool -Name "FFmpeg"         -Cmd "ffmpeg"  -WingetId "Gyan.FFmpeg"
Ensure-Tool -Name "Docker Desktop" -Cmd "docker"  -WingetId "Docker.DockerDesktop"

Write-Host ""
Write-Host "=========================================================" -ForegroundColor Green
Write-Host " Done! Open Docker Desktop once (so Docker Engine runs)," -ForegroundColor Green
Write-Host " then double-click:  2_Start_Publisher.bat" -ForegroundColor Cyan
Write-Host "=========================================================" -ForegroundColor Green
