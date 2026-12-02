<#
.SYNOPSIS
  Supervisor started by Task Scheduler. Runs the bot, restarts it if it exits, and passes
  --live only when config.yaml says `mode: live` (the bot still requires LWBOT_LIVE_CONFIRM
  and API keys in .env before it will send a real order).

  Logs: logs\bot.log (the bot's own rotating log), logs\supervisor.log (starts / exits),
        logs\stderr.log and logs\stdout.log (last run's raw output, for crashes).
#>
param([Parameter(Mandatory = $true)][string]$BotDir)

$ErrorActionPreference = "Continue"
Set-Location $BotDir
New-Item -ItemType Directory -Force -Path (Join-Path $BotDir "logs") | Out-Null
$py = Join-Path $BotDir ".venv\Scripts\python.exe"
$supLog = Join-Path $BotDir "logs\supervisor.log"
$backoff = 10
$env:LWBOT_NO_CONSOLE = "1"   # the bot logs to logs\bot.log (rotating); keep stderr for crashes only

while ($true) {
    $botArgs = @("-m", "lwbot", "run")
    $cfg = [IO.File]::ReadAllText((Join-Path $BotDir "config.yaml"))
    if ($cfg -match '(?m)^mode:\s*live\b') { $botArgs += "--live" }

    $started = Get-Date
    Add-Content -Path $supLog -Value "$(Get-Date -Format o) starting: python $($botArgs -join ' ')"
    $p = Start-Process -FilePath $py -ArgumentList $botArgs -WorkingDirectory $BotDir -NoNewWindow `
        -RedirectStandardOutput (Join-Path $BotDir "logs\stdout.log") `
        -RedirectStandardError (Join-Path $BotDir "logs\stderr.log") -PassThru -Wait
    Add-Content -Path $supLog -Value "$(Get-Date -Format o) bot exited with code $($p.ExitCode)"

    # Quick crash loops (e.g. live refused because a switch is missing) back off up to 5 minutes.
    if (((Get-Date) - $started).TotalSeconds -lt 60) { $backoff = [Math]::Min($backoff * 2, 300) } else { $backoff = 10 }
    Start-Sleep -Seconds $backoff
}
