$ErrorActionPreference = 'Stop'

$taskName = 'TenderBot'
$scriptPath = Join-Path $PSScriptRoot 'task_run.bat'

$start = (Get-Date).Date.AddHours(8)
if ($start -lt (Get-Date)) {
    $start = $start.AddDays(1)
}

$action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument ('/c "' + $scriptPath + '"')
$repeat = New-ScheduledTaskTrigger -Once -At $start -RepetitionInterval (New-TimeSpan -Hours 4)

$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -WakeToRun `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -Hidden

# Триггер на разблокировку сессии (бэст-эффект; если ОС не примет —
# задача регистрируется без него).
$triggers = @($repeat)
try {
    $user = "$env:USERDOMAIN\$env:USERNAME"
    $unlock = New-CimInstance -ClassName MSFT_TaskLogonTrigger `
        -Namespace Root\Microsoft\Windows\TaskScheduler `
        -ClientOnly `
        -Property @{
            Subject            = $user
            UserId             = $user
            TriggerType        = 9
            Enabled            = $true
            SessionChangeType  = 8   # SessionUnlock (локальная)
        }
    $triggers += $unlock
} catch {
    Write-Warning "Не удалось добавить триггер разблокировки сессии: $($_.Exception.Message)"
}

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $triggers `
    -Settings $settings `
    -Description 'Tender monitoring goszakupki.by + icetrade.by' `
    -Force | Out-Null

Write-Host "Task '$taskName' created."
Write-Host "Script: $scriptPath"
Write-Host "First run: $start, then every 4 hours."
if ($settings.WakeToRun) {
    Write-Host "WakeToRun: включено (task wakes the PC)."
}

# Еженедельный прогон ИИ без предфильтра (воскресенье 10:00), отчёт — в ALERT.
$repassName = 'TenderBotRepass'
$repassScript = Join-Path $PSScriptRoot 'task_run_repass.bat'
$repassAction = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument ('/c "' + $repassScript + '"')
$repassTrigger = New-ScheduledTaskTrigger -Weekly -WeeksInterval 1 `
    -DaysOfWeek Sunday -At '10:00'
$repassSettings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -WakeToRun `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -Hidden

Register-ScheduledTask `
    -TaskName $repassName `
    -Action $repassAction `
    -Trigger $repassTrigger `
    -Settings $repassSettings `
    -Description 'Weekly AI re-pass without the scripted prefilter, report to ALERT' `
    -Force | Out-Null

Write-Host ""
Write-Host "Task '$repassName' created. Weekly Sunday 10:00, report to ALERT."