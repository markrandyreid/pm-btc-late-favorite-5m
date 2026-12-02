<#
.SYNOPSIS
  Switches a bot (or both) back to paper mode and restarts it. Keys stay in .env.
    .\go-paper.ps1 -Bot pm-btc-late-favorite-15m
    .\go-paper.ps1            # both bots
#>
[CmdletBinding()]
param([string]$Bot = "", [string]$Root = "C:\lwbot")
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "common.ps1")

$bots = if ($Bot) { @($Bot) } else { $script:AllBots }
foreach ($b in $bots) {
    $dir = Join-Path $Root $b
    if (-not (Test-Path $dir)) { continue }
    Stop-Bot $dir $b
    Set-EnvValues (Join-Path $dir ".env") @{ LWBOT_LIVE_CONFIRM = "" }
    Set-Mode $dir "paper"
    Start-Bot $b
    Write-Ok "$b is back in PAPER mode"
}
