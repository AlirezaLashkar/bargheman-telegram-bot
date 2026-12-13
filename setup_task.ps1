param(
    [string]$TaskName = "BarghemanOutageNotifier",
    [string[]]$RunTimes = @("08:00", "19:00"),
    [string]$PythonExe = ""
)

$ErrorActionPreference = "Stop"

$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path

if (-not $PythonExe) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $cmd) {
        throw "Python executable not found in PATH. Pass -PythonExe 'C:\path\to\pythonw.exe' explicitly."
    }
    $pyDir = Split-Path -Parent $cmd.Source
    $pythonw = Join-Path $pyDir "pythonw.exe"
    $PythonExe = if (Test-Path $pythonw) { $pythonw } else { $cmd.Source }
}

$MainPy = Join-Path $ProjectDir "main.py"

$ConfigPath = Join-Path $ProjectDir "config.json"
if (Test-Path $ConfigPath) {
    try {
        $cfg = Get-Content $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($cfg.run_times -and $cfg.run_times.Count -gt 0) {
            $RunTimes = @($cfg.run_times)
        } elseif ($cfg.run_time) {
            $RunTimes = @($cfg.run_time)
        }
    } catch {
        Write-Warning "Could not parse run_times from config.json; using $($RunTimes -join ', ')."
    }
}

$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument "`"$MainPy`" run --if-due" -WorkingDirectory $ProjectDir
$Triggers = @()
foreach ($t in $RunTimes) {
    $Triggers += New-ScheduledTaskTrigger -Daily -At $t
}
$Triggers += New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Triggers += New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 10)

$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5)

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Triggers `
    -Settings $Settings `
    -Description "Daily Bargheman power outage check with Hibernate/offline catch-up" `
    -Force | Out-Null

Write-Host "Scheduled task '$TaskName' registered using '$PythonExe' (daily: $($RunTimes -join ', ') + logon($env:USERNAME) + 10m catch-up)."
