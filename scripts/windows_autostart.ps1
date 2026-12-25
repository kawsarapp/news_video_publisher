# Register or remove Windows Auto-Start Scheduled Task for News Video Publisher (#5)
param(
    [switch]$Remove
)

$ErrorActionPreference = "Stop"
$TaskName = "NewsVideoPublisherAutoStart"
$RootDir = Split-Path -Parent $PSScriptRoot
$TrayScript = Join-Path $RootDir "scripts\windows_tray.ps1"

if ($Remove) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "[OK] Removed Windows Auto-Start task ($TaskName)." -ForegroundColor Yellow
    exit 0
}

$Action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$TrayScript`"" -WorkingDirectory $RootDir
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Description "Auto-starts News Video Publisher System Tray & 24/7 upload services on Windows login." -Force | Out-Null
Write-Host "[OK] Registered Windows Auto-Start task: $TaskName" -ForegroundColor Green
