# pm-btc-late-favorite-5m

**Strategy #1 from the strategy report: late-window favorite, maker-only, distance-gated**, for
Polymarket US **5m BTC Up/Down** markets. Companion repo:
[pm-btc-late-favorite-15m](https://github.com/markrandyreid/pm-btc-late-favorite-15m).

> **Not financial advice.** This is research code. Its edge is thin and one loss wipes out
> 13-30 wins. Run it in paper mode, then live at minimum size, and don't scale up until
> `python -m lwbot report` says the validation gate has passed.

## The idea

In the last 90 seconds of each window (until 20 s before the close), rest a **post-only bid at
90-95c** on the side that is currently winning, but only when all four checks pass:

| Check | Rule |
|---|---|
| **Distance gate** | `abs(ln(S/K)) > k_sigma * sigma_1s * sqrt(tau_eff) + basis_buffer`, where K is the strike, S is the projected settlement value, tau_eff is the effective time left (see below) and sigma is the EWMA volatility of 10-second returns |
| **Flow filter** | taker flow across the feed's exchanges over the last few seconds isn't running hard against that side |
| **1-minute TA (optional)** | the 1-minute candlestick trend (RSI, EMA 9/21 cross, MACD, VWAP) isn't pointing against that side, and RSI isn't stretched to an extreme in that direction. Off until the tuner shows it helps |
| **Market agrees** | the Polymarket book's best bid on that side is at least `min_book_bid` (85c) |
| **Edge** | model `P(win) - bid >= min_edge`. Maker orders pay no fee, so that is the whole edge |

The bid improves the best bid by one tick (front of the queue), capped at `max_bid`. The order is
**cancelled immediately** if any check fails, re-posted if the best price moves, and always cancelled
at the cutoff. There is one order and one position per window, and one open position at a time.

**Why the 5-minute version is stricter.** A Stanford/SMU study found 5-minute settlement on
Polymarket's international site invited spot manipulation in the final seconds (much less at 15
minutes). Polymarket US settles on a 60-second average of a multi-exchange index, which should
blunt that, but the 5-minute window still leaves less room for error. This bot therefore stops
quoting **20 s before the close**, uses a wider gate (`k_sigma: 3.0`) and a lower
bid cap (`max_bid: 0.95`) than the 15-minute bot. If the gate study shows the leader flipping more often
here, raise `quote_stop_s` further before raising anything else.

## Research basis

- Across 5,787 Kalshi 15-minute BTC windows, the 90-99c leader won **93.35%** of the time at an average
  price of **93.1c**: a small edge before fees that taker fees turned negative. Maker orders avoid the fee
  (Polymarket also pays maker rebates), and the distance gate is meant to remove the windows where favorites flip.
- Bürgi, Deng & Whelan, *Makers and Takers: The Economics of the Kalshi Prediction Market*
  (CESifo WP 12122, 2025/26): favorites win more often than their price implies, and makers beat takers.
- Order-flow imbalance predicts BTC moves over seconds to tens of seconds (Cont, Kukanov & Stoikov 2014;
  Silantyev 2019; Bieganowski 2026), so it is used here as a **cancel filter**, not a forecast.
- Stanford/SMU (2026): 5-minute Polymarket settlement invites last-seconds manipulation; much less at 15 minutes.

The main unknown is **adverse selection**: resting bids tend to fill just as the favorite stops being one.
The bot measures that directly (see `report`).

## Setup on Windows (EC2 or desktop)

```powershell
# Python 3.11+ from python.org, then in the repo folder:
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
pytest                                   # all tests should pass
copy .env.example .env                   # fill in keys only when you're ready for live
```

macOS/Linux: `python -m venv .venv && source .venv/bin/activate`, then the same commands.

Environment variables are read from the process environment. On Windows you can set them for the
session with `$env:POLYMARKET_KEY_ID="..."` or permanently with `setx POLYMARKET_KEY_ID "..."`.

## Workflow

```powershell
# 1. Find the market slugs (no key needed)
python -m lwbot markets

# 2. Calibrate the gate on history: leader win rate when the gate first opens, per k
#    (--ta also tests the 1-minute RSI / trend filters)
python -m lwbot gatestudy --start 2026-11-01 --end 2026-11-30 --ta

# 3. Fit k_sigma / max_bid now (writes tuned.yaml, which overrides config.yaml)
python -m lwbot retrain

# 4. Paper trade against live Polymarket US books
python -m lwbot run

# 5. Check the results at any time
python -m lwbot report
```

## Settlement: CF Benchmarks BRTI, 60-second averages

Polymarket US's BTC Up or Down rules say the market settles on **CF Benchmarks' Bitcoin
Real-Time Index (BRTI)**, not on any single exchange. Both the start and end values are the
simple average of 60 BRTI readings taken in the **minute before** each time, rounded to the
cent. Up wins if end >= start.

The bot follows that rule exactly (`strike_mode: brti`):

- **Price feed.** BRTI itself is a licensed index, so the bot builds a stand-in from public
  trades on Coinbase, Kraken, Bitstamp and Gemini (`feed_venues`). Each second it takes the
  **median** of each exchange's latest price, using only exchanges that traded in the last 10 s.
  The median ignores a single venue's spike. Order flow and 1-minute candles use the same
  combined feed. `basis_buffer_bps` covers the small gap between this stand-in and the real BRTI.
- **Strike.** The average of the 60 readings before the window opens. It's known the moment
  the window starts, so the bot must be running at least a minute before a window to trade it.
- **Projected settlement.** Inside the final minute, readings are being locked in. The bot
  projects the final average as (known readings + current price x readings left) / 60, and
  shrinks the uncertainty to match: with 30 s left about half the average is already fixed,
  so the effective time left is about 2.4 s, not 30 s. Before the final minute the averaging
  itself removes uncertainty too (about 40 s worth). The gate, the model probability and the
  replay in `gatestudy` all use this same math.
- **Paper settlement** uses the same 60-second averages from the feed, rounded to the cent.
  Live trades use Polymarket's own settlement.

## 1-minute candlestick trend analysis

The bot builds 1-minute OHLCV candles from the combined price feed (seeded with the last 5 hours
of Coinbase candles at startup) and, once per completed bar, computes:

| Indicator | Settings | Vote in `trend_score` |
|---|---|---|
| EMA fast vs slow | 9 / 21 | +1 if EMA9 > EMA21, else -1 |
| MACD histogram | 12 / 26 / 9 | sign of the histogram |
| RSI (Wilder) | 14 | (RSI - 50) / 25, clipped to +-1 |
| Close vs rolling VWAP | 60 bars | +1 above, -1 below |
| Bollinger %B, ATR % | 20 / 2, 14 | logged for analysis, not voted |

`trend_score` is the average of the four votes, from -1 (strong down) to +1 (strong up). Only
completed bars are used, so nothing looks ahead. Two optional filters use it:

- **Trend filter** (`ta_max_against`): skip or cancel a bid when the trend points against our
  side by more than this amount.
- **Exhaustion filter** (`rsi_exhaustion`): skip an Up bid when RSI is at or above this level
  (a Down bid at or below 100 minus it), because a stretched move is more likely to snap back
  across the strike.

Both start **off**. The literature finds short-horizon technical indicators have weak and
unstable predictive power, so the bot makes them earn their place: `gatestudy --ta` and every
retrain replay each combination of gate, trend filter and RSI filter on 1-second history. A filter
is switched on only when that combination produces a higher 95% lower bound on win rate. `report`
also splits your real fills into with-trend, neutral and against-trend, so you can see whether
the indicators matter on live fills too.

## Self-tuning (the retrain loop)

The bot re-fits its two most important settings, `k_sigma` (how far from the strike before it
quotes) and `max_bid` (the most it will pay), whenever:

- it loses **2 trades in a row** (`retrain_after_losses`), or
- **24 hours** have passed since the last retrain (`retrain_every_hours`),

and at most once per `cooldown_s`. While it retrains it cancels its order and stops quoting.

How it fits:
1. Replays the last `lookback_days` of Binance 1-second BTC prices through the exact gate the bot uses,
   with every combination of `k_grid`, `ta_against_grid` and `rsi_exhaustion_grid`.
2. For each combination, computes the **95% lower bound** of the leader's win rate when the gate opens.
3. Keeps only the combinations whose lower bound clears `min_bid + safety_margin`, sets
   `max_bid = lower bound - safety_margin`, and drops any that signal fewer than `min_signals_per_day` times a day.
   With `objective: consistency` (the default) it picks the highest worst-case win rate, using expected profit
   to break ties. With `objective: profit` it picks the most expected profit per day.
4. Checks the bot's own fills. If 20+ fills are winning less often than they paid, it steps k up one more
   notch, because the live book is picking it off harder than the replay can see.
5. Writes `tuned.yaml`, logs to `logs/tune_history.csv`, reloads, and posts to Slack.

It optimizes for **consistent wins**: a lower bound on win rate, not the average. It only tunes
the gate, the bid cap and two on/off TA filters, on purpose. At a 90%+ win rate, two losses in a row will happen by chance about once
every 100-400 trades, so a retrain that refit many parameters would mostly chase noise.

## Slack notifications

Set `SLACK_WEBHOOK_URL` to a Slack Incoming Webhook. The bot posts on start, every fill, every
settlement (with day and total P&L and the loss streak), every retrain, and when the daily loss limit is hit.

## Running on a Windows VM (recommended setup)

Everything below is scripted in `deploy/windows/`. Open **PowerShell as Administrator** on the VM:

```powershell
Set-ExecutionPolicy -Scope Process Bypass -Force
irm https://raw.githubusercontent.com/markrandyreid/pm-btc-late-favorite-15m/main/deploy/windows/install.ps1 -OutFile $env:TEMP\lwbot-install.ps1
& $env:TEMP\lwbot-install.ps1
```

`install.ps1` sets up **both** bots under `C:\lwbot`:
- installs Python 3.12 and Git with winget if needed, and syncs the Windows clock
- clones both repos, creates a virtualenv for each, installs and runs the tests
- asks once for an optional Slack webhook
- calibrates each bot on the last 30 days of history (`gatestudy --ta`, then `retrain`)
- registers a Task Scheduler task per bot (`lwbot-<repo>`) that starts at boot, restarts on
  crash, and runs in **paper mode**

Then, from `C:\lwbot\pm-btc-late-favorite-15m\deploy\windows`:

| Script | What it does |
|---|---|
| `.\status.ps1` | task state, mode, halt state, last log lines and the validation report for each bot |
| `.\go-live.ps1 -Bot <repo>` | asks for your API keys (stored only in `.env`, locked to your user), runs `lwbot check`, shows the report, asks you to type `GO LIVE <repo>`, then restarts that bot live |
| `.\go-paper.ps1 [-Bot <repo>]` | back to paper mode |
| `.\stop.ps1` | emergency halt: cancels resting orders and places nothing new (`-Resume` to undo, `-Kill` to stop the processes) |
| `.\update.ps1` | pulls the latest code, re-runs the tests, restarts in the same mode (left halted if tests fail) |

Logs live in each bot's `logs\` folder: `bot.log` (rotating), `trades.csv`, `orders.csv`,
`windows.csv`, `markouts.csv`, `ticks.csv`, `tune_history.csv`, plus `supervisor.log` and
`stderr.log` for crashes. A live bot cancels any order left over from a previous run when it starts.

## Going live

Live orders require **all four** of these:

1. `mode: live` in `config.yaml`
2. `python -m lwbot run --live`
3. `LWBOT_LIVE_CONFIRM=I_UNDERSTAND_REAL_MONEY` in the environment
4. `POLYMARKET_KEY_ID` and `POLYMARKET_SECRET_KEY` from https://polymarket.us/developer (after KYC)

Before the first live run, `python -m lwbot check --price 0.90` **previews** (does not place) a
post-only Up and Down order on the current window. Confirm:
- the market slug is right;
- the Down price convention matches `short_price_convention`;
- maker commission shows as zero (third-party summaries of the Polymarket US fee schedule describe
  a taker fee and a maker *rebate*; makers pay nothing);
- the market rules it prints. Per the Polymarket US API docs, each market sets its own
  `minimumTradeQty` (in contracts, and it can be fractional, such as 0.01) and
  `orderPriceMinTickSize`. The bot reads both for every market and skips a window if
  `shares` is below the minimum or the tick doesn't fit its 1c price grid, so `shares: 1`
  (about $0.90-0.97 a trade, under the $1.50 cap) works wherever the minimum is 1 contract or less.

The settlement rule is already confirmed (BRTI, 60-second averages; see "Settlement" above). If
Polymarket US ever changes it, `strike_mode` also supports `point` (single price) and `twap60`.

### Safety controls

| Control | Default |
|---|---|
| Max cost per trade | $1.50 |
| Daily loss limit (per bot) | $5, then no new orders until 00:00 UTC |
| Positions | 1 per window, 1 open at a time |
| Order type | post-only GTC limit, cancelled by the bot at the cutoff |
| Stale price feed (> 3 s) | cancel and stop quoting |
| `STOP` file in the working folder | cancel and halt immediately |
| Bot started mid-window | skips that window (strike unknown) |
| Shutdown (Ctrl+C) | cancels all resting orders |

## Validation (`python -m lwbot report`)

| Metric | Why it matters |
|---|---|
| Win rate vs average fill price | the break-even win rate equals the average price paid |
| Edge per share with 95% CI | must exclude zero before you scale up |
| Markouts at +5 s / +30 s | negative = you're getting picked off (adverse selection) |
| Side win rate when filled vs not filled | a big gap means fills are the losers |

**Gate:** 200+ fills, win-rate lower bound above the average fill price, and edge CI above zero.
Paper fills are optimistic (the documented paper-vs-live gap on these markets is large).

## Logs

`logs/ticks.csv` (every evaluation), `orders.csv`, `trades.csv`, `windows.csv`, `markouts.csv`,
`tune_history.csv`.

## Layout

```
src/lwbot/
  strategy.py            gate, flow filter, quote price, paper fill rule (pure functions)
  ta.py                  1-minute candlestick indicators (RSI, EMA, MACD, VWAP, Bollinger, ATR)
  bot.py                 per-window state machine, paper/live, settlement, retrain trigger
  tune.py                self-tuning of k_sigma / max_bid
  gatestudy.py           historical replay of the gate on Binance 1 s data
  feed.py                BRTI stand-in from 4 exchanges -> prices, volatility, taker flow
  exec_polymarket_us.py  Polymarket US adapter (post-only orders)
  risk.py                pre-trade checks
  report.py              validation stats
  notify.py              Slack webhook
```
