<#
.SYNOPSIS
  Switches ONE bot from paper to live trading, with checks. Run in an elevated PowerShell:
    .\go-live.ps1 -Bot pm-btc-late-favorite-15m

  Steps:
    1. asks for your Polymarket US API keys if .env doesn't have them (stored in .env,
       readable only by your user; never printed)
    2. runs `lwbot check`: previews (does NOT place) a post-only order and prints the market's
       minimum quantity, tick size and the commission Polymarket would charge
    3. shows the paper-trading validation report
    4. asks you to type the exact confirmation phrase
    5. sets mode: live + LWBOT_LIVE_CONFIRM, then restarts the bot's background task
  Undo at any time with .\go-paper.ps1 -Bot <name> (or .\stop.ps1 to halt everything).
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][ValidateSet("pm-btc-late-favorite-15m", "pm-btc-late-favorite-5m")][string]$Bot,
    [string]$Root = "C:\lwbot",
    [double]$CheckPrice = 0.90
)
$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "common.ps1")

$dir = Get-BotDir $Root $Bot
$envFile = Join-Path $dir ".env"

Write-Step "1. API keys"
$envMap = Get-EnvMap $envFile
$keyId = $envMap["POLYMARKET_KEY_ID"]
$secret = $envMap["POLYMARKET_SECRET_KEY"]
if (-not $keyId -or -not $secret) {
    Write-Host "    Create keys at https://polymarket.us/developer (after KYC)."
    $keyId = (Read-Host "    POLYMARKET_KEY_ID").Trim()
    $sec = Read-Host "    POLYMARKET_SECRET_KEY (hidden)" -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
    try { $secret = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr).Trim() }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
    if (-not $keyId -or -not $secret) { throw "Both keys are required." }
    Set-EnvValues $envFile @{ POLYMARKET_KEY_ID = $keyId; POLYMARKET_SECRET_KEY = $secret }
    Write-Ok "keys saved to $envFile (locked to $($env:USERNAME))"
} else {
    Write-Ok "keys already in .env"
}

Write-Step "2. Pre-live check (preview only, nothing is placed)"
Invoke-Lwbot $dir @("check", "--price", $CheckPrice.ToString([Globalization.CultureInfo]::InvariantCulture))
if ($LASTEXITCODE -ne 0) { throw "lwbot check failed; fix the error above before going live." }
Write-Host @"

    Confirm in the output above:
      * the slug matches the current BTC Up or Down market
      * market rules: min_qty <= risk.shares in config.yaml, tick is 0.01 / 0.005 / 0.001
      * maker commission (makerCommissionsBasisPoints) is 0 or a rebate
      * the Down preview price is the Up-side price (1 - your bid), as the API requires
"@

Write-Step "3. Paper-trading validation"
Invoke-Lwbot $dir @("report")

Write-Step "4. Confirmation"
$phrase = "GO LIVE $Bot"
Write-Host "    Real money: up to `$1.50 per trade, `$5 daily loss limit (see config.yaml)." -ForegroundColor Yellow
$typed = Read-Host "    Type exactly '$phrase' to continue"
if ($typed -ne $phrase) { Write-Warn "phrase did not match; nothing changed."; exit 1 }

Write-Step "5. Switching to live"
Stop-Bot $dir $Bot
Set-EnvValues $envFile @{ LWBOT_LIVE_CONFIRM = "I_UNDERSTAND_REAL_MONEY" }
Set-Mode $dir "live"
Start-Bot $Bot
Start-Sleep -Seconds 15
$log = Join-Path $dir "logs\bot.log"
if (Test-Path $log) { Get-Content $log -Tail 15 }
Write-Ok "$Bot is LIVE. Watch: .\status.ps1   Undo: .\go-paper.ps1 -Bot $Bot   Halt: .\stop.ps1"
