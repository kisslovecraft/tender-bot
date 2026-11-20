$ErrorActionPreference = 'Stop'

$taskName = 'TenderBotWorker'
$scriptPath = Join-Path $PSScriptRoot 'task_run_worker.bat'
$wscript = Join-Path $env:SystemRoot 'System32\wscript.exe'
$launcher = Join-Path $PSScriptRoot 'hidden_run.vbs'

# Hidden console: wscript runs the batch with window style 0, so the worker
# never appears on the taskbar.
$action = New-ScheduledTaskAction -Execute $wscript `
    -Argument ('//nologo "' + $launcher + '" "' + $scriptPath + '"')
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

# Stop the old instance (and its visible console) before installing the hidden
# replacement. Without this, "IgnoreNew" would keep the old worker running.
try {
    Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
} catch {
    # Task may not exist yet.
}
Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like '*run.py --worker*' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Milliseconds 500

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
