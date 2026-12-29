[CmdletBinding()]
param(
    [string]$TaskName = 'AxentFarm',
    [string]$PythonwPath = ''
)

$ErrorActionPreference = 'Stop'
$root   = Split-Path -Parent $MyInvocation.MyCommand.Path
$script = Join-Path $root 'axent_farm.py'

if (-not (Test-Path $script)) { throw "axent_farm.py not found in $root" }
if (-not (Test-Path (Join-Path $root 'config.json'))) {
    throw "config.json not found. Run:  python axent_farm.py add <email> <password>"
}

if (-not $PythonwPath) {
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($cmd) {
        $PythonwPath = $cmd.Source
    } else {
        $py = Get-Command python.exe -ErrorAction SilentlyContinue
        if (-not $py) { throw 'python.exe not found in PATH' }
        $candidate = Join-Path (Split-Path -Parent $py.Source) 'pythonw.exe'
        if (Test-Path $candidate) { $PythonwPath = $candidate } else { $PythonwPath = $py.Source }
    }
}
if (-not (Test-Path $PythonwPath)) { throw "interpreter not found: $PythonwPath" }

$action = New-ScheduledTaskAction -Execute $PythonwPath `
    -Argument ('"{0}" run' -f $script) `
    -WorkingDirectory $root

$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$trigger.Delay = 'PT20S'

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew `
    -Hidden

$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName `
    -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description 'AxentHost hourly credit farmer (off-screen Chrome + API wheel)' -Force | Out-Null

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 2

$info = Get-ScheduledTask -TaskName $TaskName
$taskInfo = Get-ScheduledTaskInfo -TaskName $TaskName
Write-Output "Task      : $TaskName"
Write-Output "Interpreter: $PythonwPath"
Write-Output "Action    : $($action.Execute) $($action.Arguments)"
Write-Output "State     : $($info.State)"
Write-Output "LastRun   : $($taskInfo.LastRunTime)  LastResult: $($taskInfo.LastTaskResult)"
Write-Output "Logs      : $(Join-Path $root 'farm.log')"
