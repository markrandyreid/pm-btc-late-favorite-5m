"""Configuration loaded from config.yaml plus environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .windows import TIMEFRAMES

LIVE_CONFIRM_VALUE = "I_UNDERSTAND_REAL_MONEY"


@dataclass
class StrategyConfig:
    # --- when to quote (seconds before the window closes) ---
    quote_start_s: float = 120.0     # start quoting this many seconds before close
    quote_stop_s: float = 20.0       # stop quoting / cancel this many seconds before close
    # --- distance gate: |ln(S/K)| > k * sigma_1s * sqrt(tau) + basis_buffer ---
    k_sigma: float = 2.5
    basis_buffer_bps: float = 3.0    # extra distance for Coinbase-vs-oracle basis
    min_sigma_per_sqrt_s: float = 1.5e-5  # floor on volatility so quiet tape can't fake safety
    # --- order-flow filter (Coinbase taker flow over the last ofi_lookback_s) ---
    ofi_lookback_s: float = 15.0
    ofi_min_volume_btc: float = 0.5  # below this volume the filter is neutral
    ofi_max_against: float = 0.30    # cancel/skip if flow against our side exceeds this
    # --- pricing ---
    min_bid: float = 0.90            # never bid below this (favorite must be a real favorite)
    max_bid: float = 0.96            # never bid above this
    min_book_bid: float = 0.85       # market's own best bid on our side must be >= this
    min_edge: float = 0.01           # model P(win) - bid price, per share (maker fee = 0)
    requote_ticks: int = 1           # re-post if the best bid moves this many ticks away
    # --- 1-minute candlestick TA filters (None = off; the tuner decides) ---
    ta_max_against: float | None = None   # skip if 1m trend_score opposes our side by more
    rsi_exhaustion: float | None = None   # skip Up if RSI >= this (Down if RSI <= 100 - this)
    # --- strike / settlement reference ---
    # brti   = Polymarket US rule: average of the 60 one-second readings BEFORE the open/close
    # point  = single price at the open/close; twap60 = average of the 60 s AFTER the open
    strike_mode: str = "brti"


@dataclass
class RiskConfig:
    shares: int = 5                  # shares per order (Polymarket limit-order minimum is 5)
    max_cost_usd: float = 5.0        # hard cap on one order's cost
    bankroll_usd: float = 10.0
    max_daily_loss_usd: float = 3.0
    max_trades_per_day: int = 100
    max_feed_staleness_s: float = 3.0
    kill_switch_file: str = "STOP"


@dataclass
class TuneConfig:
    enabled: bool = True
    retrain_after_losses: int = 2     # consecutive losses that trigger a retrain
    retrain_every_hours: float = 24   # also retrain on a schedule (0 = off)
    cooldown_s: float = 3600          # never retrain more often than this
    lookback_days: int = 7            # days of Binance 1 s history to replay
    k_grid: list[float] = field(default_factory=lambda: [2.0, 2.5, 3.0, 3.5, 4.0, 4.5, 5.0])
    safety_margin: float = 0.01       # bid at least this far under the win-rate lower bound
    min_gated: int = 30               # need this many gated windows to trust a k
    max_bid_cap: float = 0.97
    objective: str = "consistency"    # "consistency" (best worst-case win rate) or "profit"
    min_signals_per_day: float = 2.0  # ignore settings that almost never trade
    ta_against_grid: list = field(default_factory=lambda: [None, 0.5, 0.0])
    rsi_exhaustion_grid: list = field(default_factory=lambda: [None, 80.0])
    tuned_file: str = "tuned.yaml"    # written by the tuner, overrides strategy settings


@dataclass
class Config:
    timeframe: str = "15m"
    mode: str = "paper"              # paper | live
    poll_seconds: float = 0.5
    # Venues averaged (median) into the BRTI stand-in price
    feed_venues: list[str] = field(default_factory=lambda: ["coinbase", "kraken", "bitstamp", "gemini"])
    vol_halflife_s: float = 900.0    # EWMA half-life for 1-second volatility
    data_dir: str = "data"
    log_dir: str = "logs"
    market_search_query: str = "Bitcoin Up or Down"
    market_slug_override: str = ""   # e.g. "btc-updown-15m-{start}"
    short_price_convention: str = "long_side"  # how BUY_SHORT prices are expressed
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    tune: TuneConfig = field(default_factory=TuneConfig)

    @staticmethod
    def load(path: str | Path = "config.yaml") -> "Config":
        raw: dict[str, Any] = {}
        p = Path(path)
        if p.exists():
            raw = yaml.safe_load(p.read_text(encoding="utf-8-sig")) or {}
        strat_raw = raw.pop("strategy", None) or {}
        tune = TuneConfig(**(raw.pop("tune", None) or {}))
        tuned = p.parent / tune.tuned_file
        if tune.enabled and tuned.exists():  # tuner output overrides the hand-set values
            strat_raw.update((yaml.safe_load(tuned.read_text(encoding="utf-8-sig")) or {}).get("strategy", {}))
        strat = StrategyConfig(**strat_raw)
        risk = RiskConfig(**(raw.pop("risk", None) or {}))
        cfg = Config(**raw, strategy=strat, risk=risk, tune=tune)
        cfg.validate()
        return cfg

    def validate(self) -> None:
        s = self.strategy
        if self.timeframe not in TIMEFRAMES:
            raise ValueError(f"timeframe must be one of {list(TIMEFRAMES)}")
        if not (0 < s.quote_stop_s < s.quote_start_s < TIMEFRAMES[self.timeframe]):
            raise ValueError("need 0 < quote_stop_s < quote_start_s < window length")
        if not (0.5 < s.min_bid <= s.max_bid < 1.0):
            raise ValueError("need 0.5 < min_bid <= max_bid < 1")
        if s.strike_mode not in ("brti", "point", "twap60"):
            raise ValueError("strike_mode must be 'brti', 'point' or 'twap60'")
        if not self.feed_venues:
            raise ValueError("feed_venues must list at least one venue")
        if self.mode not in ("paper", "live"):
            raise ValueError("mode must be 'paper' or 'live'")

    @property
    def window_len(self) -> int:
        return TIMEFRAMES[self.timeframe]

    def live_allowed(self) -> bool:
        return (
            self.mode == "live"
            and os.environ.get("LWBOT_LIVE_CONFIRM") == LIVE_CONFIRM_VALUE
            and bool(os.environ.get("POLYMARKET_KEY_ID"))
            and bool(os.environ.get("POLYMARKET_SECRET_KEY"))
        )
