# Shared helpers for the lwbot Windows scripts (dot-sourced).

$script:DefaultRoot = "C:\lwbot"
$script:AllBots = @("pm-btc-late-favorite-15m", "pm-btc-late-favorite-5m")

function Write-Step($msg) { Write-Host "`n==> $msg" -ForegroundColor Cyan }
function Write-Warn($msg) { Write-Host "    ! $msg" -ForegroundColor Yellow }
function Write-Ok($msg) { Write-Host "    ok: $msg" -ForegroundColor Green }

function Write-Utf8NoBom($path, $text) {
    [IO.File]::WriteAllText($path, $text, (New-Object Text.UTF8Encoding $false))
}

function Get-BotDir($Root, $Bot) {
    $dir = Join-Path $Root $Bot
    if (-not (Test-Path (Join-Path $dir "config.yaml"))) { throw "Bot not installed at $dir (run install.ps1 first)." }
    return $dir
}

function Get-EnvMap($envFile) {
    $map = [ordered]@{}
    if (Test-Path $envFile) {
        foreach ($line in Get-Content $envFile) {
            if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$') { $map[$Matches[1]] = $Matches[2].Trim() }
        }
    }
    return $map
}

function Set-EnvValues($envFile, [hashtable]$values) {
    $lines = @()
    if (Test-Path $envFile) { $lines = @(Get-Content $envFile) }
    foreach ($k in $values.Keys) {
        $lines = @($lines | Where-Object { $_ -notmatch "^\s*$k\s*=" })
        if ($null -ne $values[$k] -and $values[$k] -ne "") { $lines += "$k=$($values[$k])" }
    }
    Write-Utf8NoBom $envFile (($lines -join "`r`n") + "`r`n")
    & icacls $envFile /inheritance:r /grant:r "$($env:USERNAME):(R,W)" "SYSTEM:(F)" "Administrators:(F)" | Out-Null
}

function Set-Mode($dir, $mode) {
    $cfg = Join-Path $dir "config.yaml"
    $text = [IO.File]::ReadAllText($cfg)
    $text = [Regex]::Replace($text, '(?m)^mode:\s*\w+', "mode: $mode")
    Write-Utf8NoBom $cfg $text
}

function Get-Mode($dir) {
    $text = [IO.File]::ReadAllText((Join-Path $dir "config.yaml"))
    if ($text -match '(?m)^mode:\s*(\w+)') { return $Matches[1] }
    return "paper"
}

function Stop-Bot($dir, $bot) {
    # Graceful as possible: STOP file makes the bot cancel resting orders on its next tick,
    # then stop the task and any python process still running from this folder.
    $stopFile = Join-Path $dir "STOP"
    $hadStop = Test-Path $stopFile
    if (-not $hadStop) { New-Item -ItemType File -Path $stopFile -Force | Out-Null }
    Start-Sleep -Seconds 3
    Stop-ScheduledTask -TaskName "lwbot-$bot" -ErrorAction SilentlyContinue
    # The bot writes its real PID (the venv launcher spawns a child python) to logs\bot.pid
    $pidFile = Join-Path $dir "logs\bot.pid"
    if (Test-Path $pidFile) {
        $botPid = [int](Get-Content $pidFile -Raw).Trim()
        $proc = Get-Process -Id $botPid -ErrorAction SilentlyContinue
        if ($proc -and $proc.ProcessName -like "python*") { Stop-Process -Id $botPid -Force -ErrorAction SilentlyContinue }
    }
    Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($dir, [StringComparison]::OrdinalIgnoreCase) } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    if (-not $hadStop) { Remove-Item $stopFile -Force -ErrorAction SilentlyContinue }
}

function Start-Bot($bot) {
    Start-ScheduledTask -TaskName "lwbot-$bot"
}

function Invoke-Lwbot($dir, [string[]]$lwArgs) {
    $py = Join-Path $dir ".venv\Scripts\python.exe"
    Push-Location $dir
    try { & $py -m lwbot @lwArgs } finally { Pop-Location }
}
