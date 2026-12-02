"""1-minute candlestick technical analysis.

All indicators use COMPLETED 1-minute bars only (no look-ahead). They are combined into:

  trend_score in [-1, 1]  average of four votes, + = bullish:
      * EMA(fast) vs EMA(slow)            (+1 / -1)
      * MACD histogram sign               (+1 / -1)
      * (RSI - 50) / 25, clipped to +-1   (momentum strength)
      * close vs session VWAP             (+1 / -1)
  rsi                     Wilder RSI(14)
  pct_b                   Bollinger %B (20, 2): 0 = lower band, 1 = upper band
  atr_pct                 ATR(14) / close

How the strategy uses them (strategy.evaluate):
  * trend filter: skip/cancel if trend_score points AGAINST the side we'd bid by more
    than `ta_max_against`;
  * exhaustion filter: skip an Up bid when RSI >= `rsi_exhaustion`, or a Down bid
    when RSI <= 100 - `rsi_exhaustion` (a stretched move is more likely to snap back
    across the strike).
Both are off by default; the tuner switches them on only if they improve the replayed
win-rate lower bound. Short-horizon technical indicators have weak and unstable
predictive power in the literature, so they earn their place on data, not by default.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass
class TAState:
    trend_score: float
    rsi: float
    pct_b: float
    atr_pct: float
    bar_ts: int  # start of the last completed bar used


def ema(x: pd.Series, n: int) -> pd.Series:
    return x.ewm(span=n, adjust=False, min_periods=n).mean()


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    rs = up / dn.replace(0, np.nan)
    out = 100 - 100 / (1 + rs)
    return out.where(dn > 0, 100.0).where(up.notna())


def indicators(bars: pd.DataFrame, fast: int = 9, slow: int = 21, rsi_n: int = 14,
               bb_n: int = 20, vwap_n: int = 60) -> pd.DataFrame:
    """bars: index = bar start (unix s), columns open/high/low/close/volume."""
    c = bars["close"].astype(float)
    out = pd.DataFrame(index=bars.index)
    e_fast, e_slow = ema(c, fast), ema(c, slow)
    macd = ema(c, 12) - ema(c, 26)
    hist = macd - ema(macd, 9)
    out["rsi"] = rsi(c, rsi_n)
    mid = c.rolling(bb_n).mean()
    sd = c.rolling(bb_n).std(ddof=0)
    out["pct_b"] = (c - (mid - 2 * sd)) / (4 * sd).replace(0, np.nan)
    tr = pd.concat([bars["high"] - bars["low"], (bars["high"] - c.shift()).abs(),
                    (bars["low"] - c.shift()).abs()], axis=1).max(axis=1)
    out["atr_pct"] = tr.ewm(alpha=1 / 14, adjust=False, min_periods=14).mean() / c
    typical = (bars["high"] + bars["low"] + c) / 3
    vol = bars["volume"].astype(float).clip(lower=1e-12)
    vwap = (typical * vol).rolling(vwap_n, min_periods=10).sum() / vol.rolling(vwap_n, min_periods=10).sum()
    votes = pd.concat([
        np.sign(e_fast - e_slow),
        np.sign(hist),
        ((out["rsi"] - 50) / 25).clip(-1, 1),
        np.sign(c - vwap),
    ], axis=1)
    out["trend_score"] = votes.mean(axis=1, skipna=False)
    return out


def latest(bars: pd.DataFrame) -> TAState | None:
    if len(bars) < 40:
        return None
    ind = indicators(bars).iloc[-1]
    if ind.isna().any():
        return None
    return TAState(float(ind.trend_score), float(ind.rsi), float(ind.pct_b),
                   float(ind.atr_pct), int(bars.index[-1]))


def ta_blocks(side: str, ta: TAState | None, max_against: float | None,
              rsi_exhaustion: float | None) -> str | None:
    """Reason the TA filters block a bid on `side`, or None."""
    if ta is None:
        return None
    toward = ta.trend_score if side == "up" else -ta.trend_score
    if max_against is not None and toward < -max_against:
        return f"1m trend against {side} ({toward:+.2f})"
    if rsi_exhaustion is not None:
        if side == "up" and ta.rsi >= rsi_exhaustion:
            return f"RSI exhausted up ({ta.rsi:.0f})"
        if side == "down" and ta.rsi <= 100 - rsi_exhaustion:
            return f"RSI exhausted down ({ta.rsi:.0f})"
    return None
