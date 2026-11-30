# Requires: Administrator PowerShell on the GMKtec NucBox G10 Mini PC (Windows 11)
$ErrorActionPreference = "Stop"

Write-Host "1. Writing %USERPROFILE%\.wslconfig (1GB RAM cap, 2 CPU cores, 0 swap)..."
$wslConfigPath = Join-Path $env:USERPROFILE ".wslconfig"
@"
[wsl2]
memory=1GB
processors=2
swap=0
"@ | Set-Content -Path $wslConfigPath -Encoding UTF8

Write-Host "2. Creating C:\garmincoach directory..."
New-Item -ItemType Directory -Force -Path "C:\garmincoach" | Out-Null

Write-Host "3. Registering GarminCoachStartup Scheduled Task (headless boot startup)..."
$taskName = "GarminCoachStartup"
$action = New-ScheduledTaskAction `
    -Execute "docker" `
    -Argument "compose -f C:\garmincoach\docker-compose.minipc.yml up -d" `
    -WorkingDirectory "C:\garmincoach"
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -Hidden

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Description "Start My Garmin Coach Docker stack silently in the background" `
    -Force | Out-Null

Write-Host "Done! Place docker-compose.minipc.yml, registrar.py, and .env.prod in C:\garmincoach and run:"
Write-Host "  docker compose -f C:\garmincoach\docker-compose.minipc.yml up -d"
