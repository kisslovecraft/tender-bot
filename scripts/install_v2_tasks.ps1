$ErrorActionPreference = 'Stop'

# v2 tasks: cheap collection every 4 hours, one deep-review pass at night.

$wscript = Join-Path $env:SystemRoot 'System32\wscript.exe'
$launcher = Join-Path $PSScriptRoot 'hidden_run.vbs'
$user = "$env:USERDOMAIN\$env:USERNAME"
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

function Register-HiddenTask {
    param(
        [string]$Name,
        [string]$Batch,
        [object]$Trigger,
        [object]$Settings,
        [string]$Description
    )
    $scriptPath = Join-Path $PSScriptRoot $Batch
    $action = New-ScheduledTaskAction -Execute $wscript `
        -Argument ('//nologo "' + $launcher + '" "' + $scriptPath + '"')
    Register-ScheduledTask -TaskName $Name -Action $action -Trigger $Trigger `
        -Settings $Settings -Principal $principal -Description $Description -Force | Out-Null
    Write-Host "Task '$Name' created."
}

# 1. Collection: no AI, every 4 hours.
$collectStart = (Get-Date).Date
if ($collectStart -lt (Get-Date)) {
    $collectStart = $collectStart.AddDays(1)
}
$collectTrigger = New-ScheduledTaskTrigger -Once -At $collectStart `
    -RepetitionInterval (New-TimeSpan -Hours 4)
$collectSettings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -WakeToRun `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -Hidden `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 1)

Register-HiddenTask -Name 'TenderBotCollect' -Batch 'task_run_collect.bat' `
    -Trigger $collectTrigger -Settings $collectSettings `
    -Description 'Tender collection without AI (v2): every 4 hours'

# 2. Deep review: gate -> review -> digest, once a day at 04:20. The 04:00
# collection must finish first, otherwise the gate never sees its tenders.
$reviewTrigger = New-ScheduledTaskTrigger -Daily -At '04:20'
$reviewSettings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -WakeToRun `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -Hidden `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero)

Register-HiddenTask -Name 'TenderBotReview' -Batch 'task_run_review.bat' `
    -Trigger $reviewTrigger -Settings $reviewSettings `
    -Description 'Deep review pass (gate, review, digest) once a day'

# 3. Live digest: refresh bid protocols and edit the latest digest message in
# each topic. Old daily digests stay; only the newest one is updated.
$liveStart = (Get-Date).AddMinutes(5)
$liveTrigger = New-ScheduledTaskTrigger -Once -At $liveStart `
    -RepetitionInterval (New-TimeSpan -Minutes 30)
$liveSettings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -Hidden `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 20)

Register-HiddenTask -Name 'TenderBotDigestLive' -Batch 'task_run_digest_live.bat' `
    -Trigger $liveTrigger -Settings $liveSettings `
    -Description 'Update the latest digest message with current bid counts'

# The old AI-scoring cycle and weekly repass are superseded by v2.
foreach ($legacy in 'TenderBot', 'TenderBotRepass') {
    try {
        Disable-ScheduledTask -TaskName $legacy -ErrorAction Stop | Out-Null
        Write-Host "Legacy task '$legacy' disabled."
    } catch {
        Write-Host "Legacy task '$legacy' not found (ok)."
    }
}

Write-Host ''
Write-Host 'Done:'
Write-Host '  TenderBotCollect    - every 4 hours, no AI'
Write-Host '  TenderBotReview     - daily 04:20, gate + deep review + digest'
Write-Host '  TenderBotDigestLive - every 30 minutes, updates the latest digest'
Write-Host '  TenderBotWorker     - unchanged (Telegram buttons)'
