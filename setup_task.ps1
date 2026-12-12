param(
    [string]$TaskName = "BarghemanOutageNotifier",
    [string[]]$RunTimes = @("08:00", "19:00"),
    [string]$PythonExe = ""
)

$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path

if (-not $PythonExe) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $cmd) {
        throw "Python executable not found in PATH. Pass -PythonExe 'C:\path\to\python.exe' explicitly."
    }
    $PythonExe = $cmd.Source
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

$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument "`"$MainPy`" run" -WorkingDirectory $ProjectDir
$Triggers = @()
foreach ($t in $RunTimes) {
    $Triggers += New-ScheduledTaskTrigger -Daily -At $t
}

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
    -Description "Daily Bargheman power outage check and Telegram channel notification" `
    -Force | Out-Null

Write-Host "Scheduled task '$TaskName' registered using '$PythonExe' for daily execution at: $($RunTimes -join ', ')."
