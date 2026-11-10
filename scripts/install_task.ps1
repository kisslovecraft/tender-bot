$ErrorActionPreference = 'Stop'

$taskName = 'TenderBot'
$scriptPath = Join-Path $PSScriptRoot 'task_run.bat'

$start = (Get-Date).Date.AddHours(8)
if ($start -lt (Get-Date)) {
    $start = $start.AddDays(1)
}

$action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument ('/c "' + $scriptPath + '"')
$trigger = New-ScheduledTaskTrigger -Once -At $start -RepetitionInterval (New-TimeSpan -Hours 4)
$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -Hidden

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Description 'Tender monitoring goszakupki.by' `
    -Force | Out-Null

Write-Host "Task '$taskName' created."
Write-Host "Script: $scriptPath"
Write-Host "First run: $start, then every 4 hours."
