<#
.SYNOPSIS
  Emergency halt. Creates the STOP file in each bot folder: the bot cancels its resting
  order and places nothing new, but keeps running (so open positions still settle and get
  logged). -Resume removes the STOP files. -Kill also stops the background tasks.
    .\stop.ps1             # halt both bots
    .\stop.ps1 -Resume     # resume both
    .\stop.ps1 -Kill       # halt and stop the processes (they restart at next boot)
#>
[CmdletBinding()]
param([string]$Bot = "", [string]$Root = "C:\lwbot", [switch]$Resume, [switch]$Kill)
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "common.ps1")

$bots = if ($Bot) { @($Bot) } else { $script:AllBots }
foreach ($b in $bots) {
    $dir = Join-Path $Root $b
    if (-not (Test-Path $dir)) { continue }
    $stopFile = Join-Path $dir "STOP"
    if ($Resume) {
        Remove-Item $stopFile -Force -ErrorAction SilentlyContinue
        $t = Get-ScheduledTask -TaskName "lwbot-$b" -ErrorAction SilentlyContinue
        if ($t -and $t.State -ne "Running") { Start-Bot $b }
        Write-Ok "$b resumed"
        continue
    }
    New-Item -ItemType File -Path $stopFile -Force | Out-Null
    Write-Ok "$b halted (STOP file created)"
    if ($Kill) {
        Start-Sleep -Seconds 3
        Stop-Bot $dir $b
        New-Item -ItemType File -Path $stopFile -Force | Out-Null  # stays halted after restart
        Write-Ok "$b process stopped"
    }
}
