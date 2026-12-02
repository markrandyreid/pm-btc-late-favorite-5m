<#
.SYNOPSIS
  Pulls the latest code for each bot, re-runs the tests, and restarts it in its current mode.
  If the tests fail the bot is left stopped and halted.
    .\update.ps1
#>
[CmdletBinding()]
param([string]$Bot = "", [string]$Root = "C:\lwbot")
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "common.ps1")

$bots = if ($Bot) { @($Bot) } else { $script:AllBots }
foreach ($b in $bots) {
    $dir = Join-Path $Root $b
    if (-not (Test-Path (Join-Path $dir ".git"))) { Write-Warn "$b is not a git checkout; re-run install.ps1"; continue }
    Write-Step "Updating $b (mode: $(Get-Mode $dir))"
    Stop-Bot $dir $b
    # Keep local edits to config.yaml (mode, limits) across the pull
    $cfgPath = Join-Path $dir "config.yaml"
    $mode = Get-Mode $dir
    $local = [IO.File]::ReadAllText($cfgPath)
    Write-Utf8NoBom "$cfgPath.bak" $local
    $before = (git -C $dir rev-parse HEAD).Trim()
    git -C $dir checkout -- config.yaml
    git -C $dir pull --ff-only
    if ($LASTEXITCODE -ne 0) { Write-Utf8NoBom $cfgPath $local; throw "git pull failed for $b" }
    git -C $dir diff --quiet $before HEAD -- config.yaml
    if ($LASTEXITCODE -eq 0) {
        Write-Utf8NoBom $cfgPath $local           # upstream didn't touch config: keep yours
    } else {
        Set-Mode $dir $mode                        # upstream changed config: take it, keep the mode
        Write-Warn "config.yaml changed upstream; your previous version is in config.yaml.bak"
    }
    $py = Join-Path $dir ".venv\Scripts\python.exe"
    Push-Location $dir
    try {
        & $py -m pip install -e ".[dev]" --quiet
        & $py -m pytest -q
        $ok = ($LASTEXITCODE -eq 0)
    } finally { Pop-Location }
    if (-not $ok) {
        New-Item -ItemType File -Path (Join-Path $dir "STOP") -Force | Out-Null
        Write-Warn "tests failed; $b left stopped with a STOP file"
        continue
    }
    Start-Bot $b
    Write-Ok "$b updated and restarted"
}
