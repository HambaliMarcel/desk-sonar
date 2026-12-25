<#
.SYNOPSIS
  Start Desk Sonar with Windows.
.DESCRIPTION
  Makes a scheduled task that starts the service without a window when you sign in, and looks every 15 minutes whether
  it still runs. Run it again after moving the folder or changing the Python version.
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File startup.ps1
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File startup.ps1 -Remove
#>
param([switch]$Remove, [string]$Name = 'DeskSonar', [string]$Python = 'python')
$ErrorActionPreference = 'Stop'

if ($Remove) {
    Stop-ScheduledTask $Name
    Unregister-ScheduledTask $Name -Confirm:$false
    "$Name is stopped and no longer starts with Windows. Your data is still in $PSScriptRoot\data."
    return
}

$exe = & $Python -c "import numpy, psutil, sounddevice, sys; print(sys.executable)"
if ($LASTEXITCODE) { throw "Install the packages first: $Python -m pip install -r requirements.txt" }

$task = @{
    TaskName    = $Name
    Description = 'Desk Sonar and its dashboard on http://127.0.0.1:8740'
    Action      = New-ScheduledTaskAction -Execute ($exe -replace 'python\.exe$', 'pythonw.exe') -Argument 'service.py' -WorkingDirectory $PSScriptRoot
    Trigger     = @(
        New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
        New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 15)
    )
    Settings    = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit 0 -StartWhenAvailable `
        -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
}
Register-ScheduledTask @task -Force | Out-Null
Start-ScheduledTask $Name
"$Name is running and starts when you sign in: http://127.0.0.1:8740"
