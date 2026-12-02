"""Historical check of the distance gate on Binance 1-second BTCUSDT klines.

For every window in the date range it replays the quote window second by second and asks:
when the gate first opens, does the leading side go on to win? The win rate is the
highest average fill price the strategy can afford (maker orders pay no fee), so use it
to pick `k_sigma` and `max_bid`.

With strike_mode "brti" it applies Polymarket US's rule (strike and close are each the average
of the 60 one-second readings in the minute before, rounded to the cent) and the same
settlement projection as the live bot.

Caveats: Binance BTCUSDT is not CF Benchmarks' BRTI, which Polymarket US settles on, so
near-strike outcomes can differ; and a gated second is not a fill (fills cluster where you're wrong).
Treat the result as an upper bound on the live win rate.
"""
from __future__ import annotations

import io
import logging
import math
import zipfile
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

from .config import StrategyConfig
from .feed import BRTI_AVG_S as AVG, SAMPLE_S
from .report import wilson
from .ta import indicators

log = logging.getLogger(__name__)
URL = "https://data.binance.vision/data/spot/daily/klines/BTCUSDT/1s/BTCUSDT-1s-{d}.zip"


def download(start: date, end: date, data_dir: str) -> list[Path]:
    out_dir = Path(data_dir) / "binance_1s"
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    with httpx.Client(timeout=120, follow_redirects=True) as c:
        d = start
        while d <= end:
            p = out_dir / f"BTCUSDT-1s-{d}.csv"
            if not p.exists():
                r = c.get(URL.format(d=d))
                if r.status_code != 200:
                    log.warning("no data for %s (HTTP %s)", d, r.status_code)
                    d += timedelta(days=1)
                    continue
                with zipfile.ZipFile(io.BytesIO(r.content)) as z:
                    p.write_bytes(z.read(z.namelist()[0]))
                log.info("downloaded %s", p.name)
            paths.append(p)
            d += timedelta(days=1)
    return paths


def load_klines(paths: list[Path]) -> pd.DataFrame:
    """Per-second OHLCV from Binance kline CSVs, indexed by unix second."""
    frames = []
    cols = ["t", "open", "high", "low", "close", "volume"]
    for p in paths:
        df = pd.read_csv(p, header=None, usecols=[0, 1, 2, 3, 4, 5], names=cols)
        if not str(df["t"].iloc[0]).isdigit():  # some files carry a header row
            df = df.iloc[1:]
        df = df.astype({"t": "int64", "open": float, "high": float, "low": float,
                        "close": float, "volume": float})
        div = 1_000_000 if df["t"].iloc[0] > 10**14 else 1000  # microseconds since 2025, else ms
        frames.append(df.set_index(df["t"] // div)[cols[1:]])
    k = pd.concat(frames).sort_index()
    return k[~k.index.duplicated(keep="last")]


def load_closes(paths: list[Path]) -> pd.Series:
    s = load_klines(paths)["close"]
    full = np.arange(s.index[0], s.index[-1] + 1)
    return s.reindex(full).ffill()


def minute_bars(k: pd.DataFrame) -> pd.DataFrame:
    """Aggregate per-second klines (or a close-only Series) into 1-minute OHLCV bars."""
    if isinstance(k, pd.Series):
        k = pd.DataFrame({"open": k, "high": k, "low": k, "close": k, "volume": 1.0})
    g = k.groupby(k.index // 60 * 60)
    return pd.DataFrame({"open": g["open"].first(), "high": g["high"].max(),
                         "low": g["low"].min(), "close": g["close"].last(),
                         "volume": g["volume"].sum()})


def _norm_cdf(x: np.ndarray) -> np.ndarray:
    """Vectorised normal CDF (Abramowitz & Stegun 7.1.26, |error| < 1.5e-7)."""
    z = np.abs(x) / math.sqrt(2)
    t = 1 / (1 + 0.3275911 * z)
    poly = t * (0.254829592 + t * (-0.284496736 + t * (1.421413741 + t * (-1.453152027
                                                                          + t * 1.061405429))))
    erf = 1 - poly * np.exp(-z * z)
    return 0.5 * (1 + np.sign(x) * erf)


def sigma_series(close: pd.Series, halflife_s: float) -> pd.Series:
    r = np.log(close).diff(SAMPLE_S)
    var10 = (r * r).ewm(halflife=halflife_s, min_periods=600).mean()
    return np.sqrt(var10 / SAMPLE_S)


def projection_arrays(close: pd.Series, ends: np.ndarray, secs: np.ndarray, px: np.ndarray,
                      taus: np.ndarray, mode: str) -> tuple[np.ndarray, np.ndarray]:
    """Vectorised strategy.settle_projection for every (window, second) in the replay."""
    if mode == "point":
        return px, np.broadcast_to(taus[None, :].astype(float), px.shape)
    # brti and twap60 both settle on the average of seconds end-60 ... end-1
    t0 = int(close.index[0])
    first_avg = ends[:, None] - AVG
    cs = np.concatenate([[0.0], np.cumsum(close.values)])  # cs[i] = sum of first i seconds
    m = np.clip(secs - first_avg + 1, 0, AVG)
    lo = np.clip(first_avg - t0, 0, None).astype(np.int64)
    hi = np.clip(secs - t0 + 1, 0, None).astype(np.int64)
    known_sum = np.where(m > 0, cs[hi] - cs[lo], 0.0)
    r = AVG - m
    inside = m > 0
    center = np.where(inside, (known_sum + r * px) / AVG, px)
    pre = np.maximum(first_avg - secs, 0)
    tau_eff = np.where(inside, r * (r + 1) * (2 * r + 1) / (6 * AVG * AVG),
                       pre + (AVG + 1) * (2 * AVG + 1) / (6 * AVG))
    return center, tau_eff


def study(close: pd.Series, window_len: int, s: StrategyConfig, k_grid: list[float],
          halflife_s: float = 900.0, bars: pd.DataFrame | None = None,
          ta_against_grid: list | None = None, rsi_grid: list | None = None) -> pd.DataFrame:
    """Replay the gate. Each row is one (k, ta_max_against, rsi_exhaustion) combination."""
    ta_against_grid = ta_against_grid or [None]
    rsi_grid = rsi_grid or [None]
    sig = sigma_series(close, halflife_s).clip(lower=s.min_sigma_per_sqrt_s)
    mode = s.strike_mode
    ref = close if mode == "point" else close.rolling(AVG).mean()  # rolling mean ends at its index
    t0 = int(close.index[0])
    first = (t0 // window_len + 1) * window_len + 3600  # skip an hour for the vol warm-up
    starts = np.arange(first, int(close.index[-1]) - window_len, window_len)
    ends = starts + window_len
    if mode == "point":
        strike_t, close_t = starts, ends
    elif mode == "brti":  # average of the 60 readings in the minute BEFORE the open / close
        strike_t, close_t = starts - 1, ends - 1
    else:  # twap60: 60 s after the open / last 60 s up to the close
        strike_t, close_t = starts + AVG - 1, ends - 1
    strike = ref.reindex(strike_t).values
    final = ref.reindex(close_t).values
    if mode == "brti":  # Polymarket rounds both values to the cent
        strike, final = np.round(strike, 2), np.round(final, 2)
    up_won = final >= strike

    taus = np.arange(int(s.quote_start_s), int(s.quote_stop_s), -1)  # seconds left
    secs = ends[:, None] - taus[None, :]
    px = close.reindex(secs.ravel()).values.reshape(secs.shape)
    sg = sig.reindex(secs.ravel()).values.reshape(secs.shape)
    ok = ~(np.isnan(px).any(1) | np.isnan(sg).any(1) | np.isnan(strike) | np.isnan(final))
    px, sg, strike_, up_won_ = px[ok], sg[ok], strike[ok], up_won[ok]
    secs_ok = secs[ok]

    center, tau_eff = projection_arrays(close, ends[ok], secs_ok, px, taus, mode)
    d = np.log(center / strike_[:, None])
    scale = sg * np.sqrt(np.maximum(tau_eff, 1e-9))
    buf = s.basis_buffer_bps / 1e4
    n_win = len(d)

    # 1-minute TA as of the last COMPLETED bar before each second
    use_ta = any(a is not None for a in ta_against_grid) or any(r is not None for r in rsi_grid)
    if use_ta:
        ind = indicators(bars if bars is not None else minute_bars(close))
        last_bar = (secs_ok // 60) * 60 - 60
        trend = ind["trend_score"].reindex(last_bar.ravel()).values.reshape(last_bar.shape)
        rsi_v = ind["rsi"].reindex(last_bar.ravel()).values.reshape(last_bar.shape)
    up_side = d > 0
    toward = np.where(up_side, 1.0, -1.0) * (trend if use_ta else 0.0)

    rows = []
    combos = [(k, a, r) for k in k_grid for a in ta_against_grid for r in rsi_grid]
    for k, against, rsi_ex in combos:
        mask = np.abs(d) > k * scale + buf
        if against is not None:
            mask &= ~(toward < -against)  # NaN TA (warm-up) -> comparison False -> allowed
        if rsi_ex is not None:
            mask &= ~((up_side & (rsi_v >= rsi_ex)) | (~up_side & (rsi_v <= 100 - rsi_ex)))
        has = mask.any(1)
        idx = mask.argmax(1)
        d_first = d[np.arange(n_win), idx]
        side_up = d_first > 0
        won = (side_up == up_won_)[has]
        n, w = int(has.sum()), int(won.sum())
        lo, _ = wilson(w, n)
        # every gated second, equally weighted (closer to "fill at any time")
        side_all = d > 0
        won_all = (side_all == up_won_[:, None])[mask]
        p_model = _norm_cdf(((np.abs(d) - buf) / scale)[mask])
        rows.append(dict(
            k=k, ta_max_against=against, rsi_exhaustion=rsi_ex, windows=n_win, gated=n, gated_pct=n / n_win if n_win else 0.0,
            win_rate_first=w / n if n else float("nan"), wilson_lo_first=lo,
            tau_first_median=float(np.median(taus[idx[has]])) if n else float("nan"),
            gated_seconds=int(mask.sum()),
            win_rate_all=float(won_all.mean()) if won_all.size else float("nan"),
            model_p_all=float(p_model.mean()) if p_model.size else float("nan"),
        ))
    return pd.DataFrame(rows)


def run(start: str, end: str, window_len: int, s: StrategyConfig, data_dir: str,
        k_grid: list[float], halflife_s: float, ta_against_grid: list | None = None,
        rsi_grid: list | None = None) -> pd.DataFrame:
    paths = download(date.fromisoformat(start), date.fromisoformat(end), data_dir)
    if not paths:
        raise SystemExit("no data downloaded")
    kl = load_klines(paths)
    close = kl["close"].reindex(np.arange(kl.index[0], kl.index[-1] + 1)).ffill()
    return study(close, window_len, replace(s), k_grid, halflife_s, bars=minute_bars(kl),
                 ta_against_grid=ta_against_grid, rsi_grid=rsi_grid)
