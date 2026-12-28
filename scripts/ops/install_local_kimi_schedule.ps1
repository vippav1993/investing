param(
    [string]$RepoRoot = (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)),
    [switch]$EnablePowerTasks
)

# Pure ASCII script on purpose: Windows PowerShell 5.1 parses ASCII without BOM cleanly.

$ErrorActionPreference = 'Stop'

$pythonExe = Join-Path $RepoRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw "Repo python not found: $pythonExe"
}

$currentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType Interactive -RunLevel Limited

function New-WeeklyWorkdaysTrigger([string]$hhmm, [string]$startBoundaryIso) {
    $at = [DateTime]::ParseExact($hhmm, 'HH:mm', [Globalization.CultureInfo]::InvariantCulture)
    $trig = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At $at
    $trig.StartBoundary = $startBoundaryIso
    return $trig
}

function Register-JobTask(
    [string]$name,
    [string]$scriptRelPath,
    [string]$extraArgs,
    [object]$trigger,
    [int]$limitMinutes,
    [bool]$enabled
) {
    $scriptPath = Join-Path $RepoRoot $scriptRelPath
    if (-not (Test-Path -LiteralPath $scriptPath)) {
        throw "Job script not found: $scriptPath"
    }
    $argString = '-u "' + $scriptPath + '" ' + $extraArgs
    $action = New-ScheduledTaskAction -Execute $pythonExe -Argument $argString -WorkingDirectory $RepoRoot
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes $limitMinutes) -MultipleInstances IgnoreNew

    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description 'MOEX-Agent scheduled job (local exchange-day guard inside script)' -Force | Out-Null

    if ($enabled) {
        Enable-ScheduledTask -TaskName $name | Out-Null
    } else {
        Disable-ScheduledTask -TaskName $name | Out-Null
    }
}

# Allow wake timers from sleep on AC power so scheduled jobs can wake a sleeping (not shut down) PC.
& powercfg.exe -setacvalueindex SCHEME_CURRENT SUB_SLEEP RTCWAKE 1 | Out-Null
& powercfg.exe -setactive SCHEME_CURRENT | Out-Null

Register-JobTask -name 'MOEX-Kimi-Analysis-Morning' -scriptRelPath 'scripts\ops\run_scheduled_kimi_job.py' -extraArgs '--kind morning' -trigger (New-WeeklyWorkdaysTrigger '09:53' '2026-12-28T09:53:00+03:00') -limitMinutes 12 -enabled $true

Register-JobTask -name 'MOEX-Kimi-Analysis-Evening' -scriptRelPath 'scripts\ops\run_scheduled_kimi_job.py' -extraArgs '--kind evening' -trigger (New-WeeklyWorkdaysTrigger '19:43' '2026-12-28T19:43:00+03:00') -limitMinutes 12 -enabled $true

$saKeyPath = Join-Path $env:USERPROFILE '.moex_yc\sa_key.json'
$powerEnabled = [bool]$EnablePowerTasks
if ($powerEnabled -and -not (Test-Path -LiteralPath $saKeyPath)) {
    throw "EnablePowerTasks requested but SA key missing: $saKeyPath"
}

Register-JobTask -name 'MOEX-VPS-Start-Morning' -scriptRelPath 'scripts\ops\vm_power_schedule.py' -extraArgs '--action start' -trigger (New-WeeklyWorkdaysTrigger '09:45' '2026-12-29T09:45:00+03:00') -limitMinutes 15 -enabled $powerEnabled

Register-JobTask -name 'MOEX-VPS-Stop-Evening' -scriptRelPath 'scripts\ops\vm_power_schedule.py' -extraArgs '--action stop' -trigger (New-WeeklyWorkdaysTrigger '20:00' '2026-12-29T20:00:00+03:00') -limitMinutes 15 -enabled $powerEnabled

$names = @('MOEX-VPS-Start-Morning', 'MOEX-Kimi-Analysis-Morning', 'MOEX-Kimi-Analysis-Evening', 'MOEX-VPS-Stop-Evening')
foreach ($n in $names) {
    $t = Get-ScheduledTask -TaskName $n
    $info = Get-ScheduledTaskInfo -TaskName $n
    [pscustomobject]@{
        TaskName = $n
        State = [string]$t.State
        StartBoundary = [string]$t.Triggers[0].StartBoundary
        NextRunTime = [string]$info.NextRunTime
        LastTaskResult = $info.LastTaskResult
    }
}
