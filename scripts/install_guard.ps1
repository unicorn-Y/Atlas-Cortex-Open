param([ValidateSet("hub","desktop")][string]$Role)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$python = Join-Path $root 'core\.venv\Scripts\pythonw.exe'
$guard = Join-Path $PSScriptRoot 'cortex_guard.py'
if (!(Test-Path $python) -or !(Test-Path $guard)) {throw 'Missing guard runtime'}
$name = 'AtlasCortexGuard'
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$action = New-ScheduledTaskAction -Execute $python -Argument ('-X utf8 "' + $guard + '" ' + $Role) -WorkingDirectory $root
$logon = New-ScheduledTaskTrigger -AtLogOn -User $user
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -Hidden -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$old = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if ($old -and $old.Actions.Arguments -ne $action.Arguments) {throw 'Unrelated task name in use'}
Register-ScheduledTask -TaskName $name -Action $action -Trigger @($logon,$repeat) -Settings $settings -Principal $principal -Force | Out-Null
Start-ScheduledTask -TaskName $name
Get-ScheduledTask -TaskName $name | Select-Object TaskName,State
