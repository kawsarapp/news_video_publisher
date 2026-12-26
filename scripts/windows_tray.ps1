# News Video Publisher — Native Windows System Tray App + 24/7 Silent Crash-Restart Watchdog (#5)
# Zero extra dependencies, zero flashing CMD windows, full UTF-8 Bangla support!
$ErrorActionPreference = "Continue"

$RootDir = Split-Path -Parent $PSScriptRoot
Set-Location $RootDir

$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUNBUFFERED = "1"

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

function Start-AllServices {
    $LogDir = Join-Path $RootDir "data\logs"
    New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

    # Ensure Docker containers are running if Docker is online
    try {
        docker info *> $null
        if ($LASTEXITCODE -eq 0) {
            docker compose -f (Join-Path $RootDir "docker-compose.windows.yml") up -d *> $null
        }
    } catch {}

    $nvp = Join-Path $RootDir ".venv\Scripts\nvp.exe"
    $arq = Join-Path $RootDir ".venv\Scripts\arq.exe"
    if (-not (Test-Path $nvp)) { return }

    $procs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue
    $hasWatch = $procs | Where-Object { $_.CommandLine -match "nvp.*watch" }
    $hasWorker = $procs | Where-Object { $_.CommandLine -match "publisher\.queue\.worker" }
    $hasDash = $procs | Where-Object { $_.CommandLine -match "nvp.*dashboard" }

    if (-not $hasWatch) {
        Start-Process -FilePath $nvp -ArgumentList "watch --interval 30" -WorkingDirectory $RootDir -WindowStyle Hidden
    }
    if (-not $hasWorker) {
        Start-Process -FilePath $arq -ArgumentList "publisher.queue.worker.WorkerSettings" -WorkingDirectory $RootDir -WindowStyle Hidden
    }
    if (-not $hasDash) {
        Start-Process -FilePath $nvp -ArgumentList "dashboard --host 127.0.0.1 --port 8787" -WorkingDirectory $RootDir -WindowStyle Hidden
    }
}

function Stop-AllServices {
    Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.CommandLine -match "nvp.*(watch|dashboard)|publisher\.queue\.worker"
    } | ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
}

# Start services immediately on launch
Start-AllServices

$tray = New-Object System.Windows.Forms.NotifyIcon
$iconFile = Join-Path $RootDir "installer\windows\nvp_icon.ico"
if (Test-Path $iconFile) {
    $tray.Icon = New-Object System.Drawing.Icon($iconFile)
} else {
    $tray.Icon = [System.Drawing.SystemIcons]::Application
}
$tray.Text = "News Video Publisher (http://127.0.0.1:8787)"
$tray.Visible = $true

$menu = New-Object System.Windows.Forms.ContextMenuStrip

$miOpen = $menu.Items.Add("Open Dashboard (http://127.0.0.1:8787)")
$miOpen.Add_Click({ Start-Process "http://127.0.0.1:8787" })

$miRestart = $menu.Items.Add("Restart Background Services")
$miRestart.Add_Click({
    Stop-AllServices
    Start-Sleep -Seconds 1
    Start-AllServices
    $tray.ShowBalloonTip(3000, "News Video Publisher", "Background Watcher, Worker & Dashboard restarted.", [System.Windows.Forms.ToolTipIcon]::Info)
})

$miAuto = $menu.Items.Add("Enable Auto-Start on Windows Boot")
$miAuto.Add_Click({
    & (Join-Path $PSScriptRoot "windows_autostart.ps1")
    $tray.ShowBalloonTip(3000, "News Video Publisher", "Auto-Start on Windows Boot enabled!", [System.Windows.Forms.ToolTipIcon]::Info)
})

$miLogs = $menu.Items.Add("Open Logs Folder")
$miLogs.Add_Click({ Start-Process explorer.exe (Join-Path $RootDir "data\logs") })

$menu.Items.Add("-") | Out-Null

$miExit = $menu.Items.Add("Stop All & Exit")
$miExit.Add_Click({
    $timer.Stop()
    Stop-AllServices
    $tray.Visible = $false
    $tray.Dispose()
    [System.Windows.Forms.Application]::Exit()
})

$tray.ContextMenuStrip = $menu
$tray.Add_DoubleClick({ Start-Process "http://127.0.0.1:8787" })

# Watchdog timer: every 15 seconds ensure Watcher, Worker & Dashboard stay alive
$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 15000
$timer.Add_Tick({ Start-AllServices })
$timer.Start()

$tray.ShowBalloonTip(3500, "News Video Publisher Running", "24/7 Watchdog active. Double-click icon to open Dashboard.", [System.Windows.Forms.ToolTipIcon]::Info)
[System.Windows.Forms.Application]::Run()
