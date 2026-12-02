<#
.SYNOPSIS
  Shows each bot's task state, mode, halt state, recent log lines and the validation report.
    .\status.ps1
    .\status.ps1 -Bot pm-btc-late-favorite-5m -Lines 40
#>
[CmdletBinding()]
param([string]$Bot = "", [string]$Root = "C:\lwbot", [int]$Lines = 15)
. (Join-Path $PSScriptRoot "common.ps1")

$bots = if ($Bot) { @($Bot) } else { $script:AllBots }
foreach ($b in $bots) {
    $dir = Join-Path $Root $b
    if (-not (Test-Path $dir)) { continue }
    $task = Get-ScheduledTask -TaskName "lwbot-$b" -ErrorAction SilentlyContinue
    $state = if ($task) { $task.State } else { "not registered" }
    $mode = (Get-Mode $dir).ToUpper()
    $halt = if (Test-Path (Join-Path $dir "STOP")) { "HALTED (STOP file)" } else { "running" }
    Write-Step "$b  |  task: $state  |  mode: $mode  |  $halt"
    $log = Join-Path $dir "logs\bot.log"
    if (Test-Path $log) { Get-Content $log -Tail $Lines } else { Write-Warn "no bot.log yet" }
    $err = Join-Path $dir "logs\stderr.log"
    if ((Test-Path $err) -and ((Get-Item $err).Length -gt 0)) {
        $tb = Select-String -Path $err -Pattern "Traceback|Error" | Select-Object -Last 3
        if ($tb) { Write-Warn "recent errors in logs\stderr.log:"; $tb | ForEach-Object { "      $($_.Line)" } }
    }
    Write-Host "    --- report ---"
    Invoke-Lwbot $dir @("report")
}
