$ErrorActionPreference = 'Stop'

$taskName = 'TenderBotWorker'
$scriptPath = Join-Path $PSScriptRoot 'task_run_worker.bat'

$action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument ('/c "' + $scriptPath + '"')
$trigger = New-ScheduledTaskTrigger -AtLogOn

$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -Hidden `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

$user = "$env:USERDOMAIN\$env:USERNAME"
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Description 'Tender Telegram buttons: local deep-analysis worker (Qwen on demand)' `
    -Force | Out-Null

Write-Host "Task '$taskName' created (at logon, restarts on failure)."
Start-ScheduledTask -TaskName $taskName
Write-Host "Task '$taskName' started."
