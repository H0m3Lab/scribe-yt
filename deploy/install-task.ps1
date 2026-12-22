# Scribe-YT worker: register the boot task (idempotent). Run as admin on the GPU PC.
#   .\install-task.ps1                 # task runs as the current user
#   .\install-task.ps1 -User someone   # or as another local account
# The worker only makes outgoing connections, so no firewall rule is needed.
param([string]$User = $env:USERNAME)
$ErrorActionPreference = 'Stop'
$account = "$env:COMPUTERNAME\$User"
if (-not (Test-Path 'C:\Scribe-YT\worker.env')) { throw 'Create C:\Scribe-YT\worker.env first (SCRIBE_YT_URL + SCRIBE_YT_WORKER_TOKEN).' }
# the token file (worker account: read only) and the folder (worker account writes only work\, models\, worker.log)
& (Join-Path $PSScriptRoot 'lock-folder.ps1') -Root 'C:\Scribe-YT' -Account $account
# --- The boot task: no time limit, up to 3 restarts a minute apart, and no admin rights for the worker.
# S4U = it runs without anyone signed in and without a stored password.
$act  = New-ScheduledTaskAction -Execute 'C:\Scribe-YT\serve-worker.cmd'
$trig = New-ScheduledTaskTrigger -AtStartup
$prin = New-ScheduledTaskPrincipal -UserId $account -LogonType S4U -RunLevel Limited
$set  = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName 'Scribe-YT Worker' -Action $act -Trigger $trig -Principal $prin -Settings $set -Force | Out-Null
Start-ScheduledTask -TaskName 'Scribe-YT Worker'
"installed (runs as $account)"
