<#
.SYNOPSIS
  Installs both late-window favorite bots on a Windows VM and runs them as auto-restarting
  background tasks in PAPER mode. Going live is a separate, deliberate step (go-live.ps1).

.DESCRIPTION
  * installs Python 3.12 and Git with winget if they are missing
  * syncs the Windows clock (the bot's strike timing depends on it)
  * clones / updates both repos under C:\lwbot, creates a virtualenv, installs, runs the tests
  * creates .env from .env.example (locked to your user) and optionally adds a Slack webhook
  * calibrates each bot on recent history (gatestudy + retrain)
  * registers a Task Scheduler task per bot that starts at boot and restarts on crash

  Run in an elevated PowerShell (Run as administrator):
    Set-ExecutionPolicy -Scope Process Bypass -Force
    .\install.ps1                      # both bots
    .\install.ps1 -Bots pm-btc-late-favorite-15m
    .\install.ps1 -SkipCalibration     # skip the history download
#>
[CmdletBinding()]
param(
    [string]$Root = "C:\lwbot",
    [string[]]$Bots = @("pm-btc-late-favorite-15m", "pm-btc-late-favorite-5m"),
    [string]$GitHubUser = "markrandyreid",
    [switch]$SkipCalibration,
    [switch]$NoService
)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

function Write-Step($msg) { Write-Host "`n==> $msg" -ForegroundColor Cyan }
function Write-Warn($msg) { Write-Host "    ! $msg" -ForegroundColor Yellow }
function Write-Ok($msg) { Write-Host "    ok: $msg" -ForegroundColor Green }

function Test-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    return (New-Object Security.Principal.WindowsPrincipal $id).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Update-PathFromRegistry {
    $machine = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $user = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$machine;$user"
}

function Get-PythonExe {
    # Prefer the py launcher, then python on PATH. Returns a full path to python.exe or $null.
    foreach ($cmd in @("py", "python")) {
        $c = Get-Command $cmd -ErrorAction SilentlyContinue
        if (-not $c) { continue }
        try {
            if ($cmd -eq "py") { $exe = & py -3 -c "import sys; print(sys.executable)" 2>$null }
            else { $exe = & python -c "import sys; print(sys.executable)" 2>$null }
            if ($LASTEXITCODE -eq 0 -and $exe -and ($exe -notmatch "WindowsApps")) {
                $ver = & $exe -c "import sys; print('%d.%d' % sys.version_info[:2])"
                $parts = $ver.Split(".")
                if ([int]$parts[0] -eq 3 -and [int]$parts[1] -ge 10) { return $exe.Trim() }
            }
        } catch { }
    }
    return $null
}

function Write-Utf8NoBom($path, $text) {
    [IO.File]::WriteAllText($path, $text, (New-Object Text.UTF8Encoding $false))
}

function Protect-File($path) {
    # Only the current user (and SYSTEM / Administrators) can read the secrets file.
    & icacls $path /inheritance:r /grant:r "$($env:USERNAME):(R,W)" "SYSTEM:(F)" "Administrators:(F)" | Out-Null
}

# ------------------------------------------------------------------ checks
if (-not (Test-Admin)) {
    throw "Please run this script in an elevated PowerShell (right-click > Run as administrator)."
}
New-Item -ItemType Directory -Force -Path $Root | Out-Null

Write-Step "Python"
$python = Get-PythonExe
if (-not $python) {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        throw "Python 3.10+ not found and winget is unavailable. Install Python 3.12 from python.org (tick 'Add to PATH'), then re-run."
    }
    winget install --id Python.Python.3.12 -e --scope machine --silent --accept-package-agreements --accept-source-agreements
    Update-PathFromRegistry
    $python = Get-PythonExe
    if (-not $python) { throw "Python install finished but python.exe was not found. Open a new PowerShell and re-run." }
}
Write-Ok $python

Write-Step "Git"
$haveGit = [bool](Get-Command git -ErrorAction SilentlyContinue)
if (-not $haveGit -and (Get-Command winget -ErrorAction SilentlyContinue)) {
    winget install --id Git.Git -e --silent --accept-package-agreements --accept-source-agreements
    Update-PathFromRegistry
    $haveGit = [bool](Get-Command git -ErrorAction SilentlyContinue)
}
if ($haveGit) { Write-Ok (git --version) } else { Write-Warn "git not available; will download zip archives instead (no auto-update)" }

Write-Step "Clock sync (strike timing depends on an accurate clock)"
try {
    Start-Service w32time -ErrorAction SilentlyContinue
    & w32tm /config /manualpeerlist:"time.windows.com,0x9 time.cloudflare.com,0x9" /syncfromflags:manual /update | Out-Null
    & w32tm /resync /force | Out-Null
    $line = (& w32tm /stripchart /computer:time.cloudflare.com /samples:1 /dataonly | Select-Object -Last 1)
    Write-Ok "offset sample: $line"
} catch { Write-Warn "could not sync the clock automatically: $_" }

# ------------------------------------------------------------------ Slack (optional, once)
$slack = ""
$answer = Read-Host "Slack Incoming Webhook URL for notifications (Enter to skip)"
if ($answer) { $slack = $answer.Trim() }

# ------------------------------------------------------------------ each bot
foreach ($bot in $Bots) {
    $dir = Join-Path $Root $bot
    Write-Step "Bot $bot -> $dir"

    if ($haveGit) {
        if (Test-Path (Join-Path $dir ".git")) {
            git -C $dir checkout -- config.yaml   # install always resets config (and to paper)
            git -C $dir pull --ff-only
        } else {
            git clone "https://github.com/$GitHubUser/$bot.git" $dir
        }
    } else {
        $zip = Join-Path $env:TEMP "$bot.zip"
        Invoke-WebRequest "https://github.com/$GitHubUser/$bot/archive/refs/heads/main.zip" -OutFile $zip -UseBasicParsing
        $tmp = Join-Path $env:TEMP "$bot-unzip"
        if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
        Expand-Archive $zip $tmp
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
        Copy-Item (Join-Path $tmp "$bot-main\*") $dir -Recurse -Force
    }

    $venvPy = Join-Path $dir ".venv\Scripts\python.exe"
    if (-not (Test-Path $venvPy)) { & $python -m venv (Join-Path $dir ".venv") }
    & $venvPy -m pip install --upgrade pip --quiet
    Push-Location $dir
    try {
        & $venvPy -m pip install -e ".[dev]" --quiet
        if ($LASTEXITCODE -ne 0) { throw "pip install failed for $bot" }

        Write-Host "    running tests..."
        & $venvPy -m pytest -q
        if ($LASTEXITCODE -ne 0) { throw "tests failed for $bot; not starting it" }
        Write-Ok "tests passed"

        $envFile = Join-Path $dir ".env"
        if (-not (Test-Path $envFile)) { Copy-Item (Join-Path $dir ".env.example") $envFile }
        if ($slack) {
            $lines = Get-Content $envFile | Where-Object { $_ -notmatch '^\s*SLACK_WEBHOOK_URL\s*=' }
            $lines += "SLACK_WEBHOOK_URL=$slack"
            Write-Utf8NoBom $envFile (($lines -join "`r`n") + "`r`n")
        }
        Protect-File $envFile

        # Make sure we start in paper mode
        $cfg = Join-Path $dir "config.yaml"
        $text = [IO.File]::ReadAllText($cfg)
        $text = [Regex]::Replace($text, '(?m)^mode:\s*\w+', 'mode: paper')
        Write-Utf8NoBom $cfg $text

        if (-not $SkipCalibration) {
            $end = (Get-Date).ToUniversalTime().AddDays(-1).ToString("yyyy-MM-dd")
            $start = (Get-Date).ToUniversalTime().AddDays(-30).ToString("yyyy-MM-dd")
            Write-Host "    calibrating on $start .. $end (downloads ~30 days of 1-second BTC data the first time)..."
            & $venvPy -m lwbot gatestudy --start $start --end $end --ta 2>&1 | Tee-Object -FilePath (Join-Path $dir "logs-gatestudy.txt")
            & $venvPy -m lwbot retrain 2>&1 | Tee-Object -FilePath (Join-Path $dir "logs-retrain.txt")
            if ($LASTEXITCODE -ne 0) { Write-Warn "calibration failed (see logs-*.txt); the bot will use config.yaml defaults" }
        }
    } finally { Pop-Location }

    if (-not $NoService) {
        $taskName = "lwbot-$bot"
        $runner = Join-Path $dir "deploy\windows\run-bot.ps1"
        $action = New-ScheduledTaskAction -Execute "powershell.exe" `
            -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$runner`" -BotDir `"$dir`"" `
            -WorkingDirectory $dir
        $trigger = New-ScheduledTaskTrigger -AtStartup
        $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType S4U -RunLevel Limited
        $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) `
            -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
        if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
            Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
        }
        Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal `
            -Settings $settings -Description "Late-window favorite bot ($bot)" | Out-Null
        Start-ScheduledTask -TaskName $taskName
        Write-Ok "task '$taskName' registered and started (PAPER mode)"
    }
}

Write-Step "Done"
Write-Host @"
Both bots are running in PAPER mode as background tasks that start at boot.

  Status / logs / report:   .\status.ps1
  Halt new orders now:      .\stop.ps1            (creates STOP files; .\stop.ps1 -Resume to undo)
  Go live (per bot):        .\go-live.ps1 -Bot pm-btc-late-favorite-15m
  Back to paper:            .\go-paper.ps1 -Bot pm-btc-late-favorite-15m

Scripts live in $Root\<bot>\deploy\windows\. Let paper trading run before going live.
"@
