$ErrorActionPreference = 'Stop'

$taskName = 'TenderBot'
$scriptPath = Join-Path $PSScriptRoot 'task_run.bat'
$wscript = Join-Path $env:SystemRoot 'System32\wscript.exe'
$launcher = Join-Path $PSScriptRoot 'hidden_run.vbs'

$start = (Get-Date).Date.AddHours(8)
if ($start -lt (Get-Date)) {
    $start = $start.AddDays(1)
}

# wscript + hidden_run.vbs starts the batch with a hidden console window, so
# scheduled runs do not leave a console on the taskbar.
$action = New-ScheduledTaskAction -Execute $wscript `
    -Argument ('//nologo "' + $launcher + '" "' + $scriptPath + '"')
$repeat = New-ScheduledTaskTrigger -Once -At $start -RepetitionInterval (New-TimeSpan -Hours 4)

$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -WakeToRun `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -Hidden

# Триггер на разблокировку сессии (best-effort). На части сборок ОС
# CIM-триггер не принимается вместе с триггером New-ScheduledTaskTrigger —
# тогда регистрируем с обычным (повторяющимся) и предупреждаем.
function Register-WithUnlock {
    param(
        [string]$Name,
        [object]$Action,
        [object[]]$BaseTriggers,
        [object]$Settings,
        [string]$Description
    )
    $unlock = $null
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
    } catch {
        Write-Warning "Не удалось построить триггер разблокировки: $($_.Exception.Message)"
        $unlock = $null
    }

    if ($unlock -ne $null) {
        # PowerShell может принять CIM-объект целиком, но не массив смешанных
        # типов; пробуем два варианта передачи.
        foreach ($var in @(@($unlock), @($BaseTriggers + $unlock))) {
            try {
                Register-ScheduledTask `
                    -TaskName $Name `
                    -Action $Action `
                    -Trigger $var `
                    -Settings $Settings `
                    -Description $Description `
                    -Force | Out-Null
                Write-Host "Task '$Name' created (с триггером разблокировки сессии)."
                return
            } catch {
                # пробуем следующий вариант
            }
        }
    }

    # Фолбэк: только базовые триггеры (повтор / расписание).
    Register-ScheduledTask `
        -TaskName $Name `
        -Action $Action `
        -Trigger $BaseTriggers `
        -Settings $Settings `
        -Description $Description `
        -Force | Out-Null
    Write-Host "Task '$Name' created (триггер разблокировки не применён — версия ОС не приняла)."
}

Register-WithUnlock `
    -Name $taskName `
    -Action $action `
    -BaseTriggers @($repeat) `
    -Settings $settings `
    -Description 'Tender monitoring goszakupki.by + icetrade.by'

Write-Host "First run: $start, then every 4 hours."
if ($settings.WakeToRun) {
    Write-Host "WakeToRun: включено (task wakes the PC)."
}

# Еженедельный прогон ИИ без предфильтра (воскресенье 10:00), отчёт — в ALERT.
$repassName = 'TenderBotRepass'
$repassScript = Join-Path $PSScriptRoot 'task_run_repass.bat'
$repassAction = New-ScheduledTaskAction -Execute $wscript `
    -Argument ('//nologo "' + $launcher + '" "' + $repassScript + '"')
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