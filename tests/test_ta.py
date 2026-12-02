import math

import numpy as np
import pandas as pd

from lwbot.config import StrategyConfig
from lwbot.feed_coinbase import CoinbaseFeed
from lwbot.gatestudy import minute_bars, study
from lwbot.strategy import Book, Snapshot, evaluate
from lwbot.ta import TAState, indicators, latest, rsi, ta_blocks


def bars_from(closes):
    c = pd.Series(closes, dtype=float)
    df = pd.DataFrame({"open": c.shift().fillna(c), "high": c + 1, "low": c - 1, "close": c,
                       "volume": 1.0})
    df.index = np.arange(len(c)) * 60
    return df


def test_rsi_extremes_and_known_value():
    assert rsi(pd.Series(np.arange(1, 60, dtype=float))).iloc[-1] == 100.0
    assert rsi(pd.Series(np.arange(60, 1, -1, dtype=float))).iloc[-1] < 1.0
    alt = pd.Series([100 + (i % 2) for i in range(80)], dtype=float)
    assert abs(rsi(alt).iloc[-1] - 50) < 5


def test_trend_score_sign():
    up = latest(bars_from(100 + np.arange(80) * 2.0))
    down = latest(bars_from(300 - np.arange(80) * 2.0))
    assert up.trend_score > 0.75 and down.trend_score < -0.75
    assert latest(bars_from(np.ones(20))) is None  # not enough bars


def test_ta_filters():
    bull = TAState(0.9, 85, 1.1, 0.001, 0)
    assert ta_blocks("up", bull, None, None) is None
    assert "against down" in ta_blocks("down", bull, 0.5, None)
    assert "exhausted up" in ta_blocks("up", bull, None, 80)
    assert ta_blocks("down", bull, None, 80) is None


def test_evaluate_respects_ta():
    s = StrategyConfig(ta_max_against=0.5)
    snap = Snapshot(60, 100_000.0, 100_000 * math.exp(0.004), 3e-5, book=Book(0.93, 0.95),
                    ta=TAState(-0.9, 30, 0.0, 0.001, 0))
    d = evaluate(snap, s)
    assert not d.quote and "trend against up" in d.reason
    snap.ta = TAState(0.9, 60, 0.8, 0.001, 0)
    assert evaluate(snap, s).quote


def test_feed_builds_completed_bars_only():
    f = CoinbaseFeed()
    for t, p in [(0, 10.0), (30, 12.0), (59, 11.0), (60, 20.0), (125, 30.0)]:
        f.on_trade(t, p, 1.0, True, recv_time=t)
    b = f.bars_df(130)
    assert list(b.index) == [0, 60]
    assert b.loc[0].tolist() == [10.0, 12.0, 10.0, 11.0, 3.0]


def test_minute_bars_and_study_ta_grid():
    rng = np.random.default_rng(2)
    n = 2 * 24 * 3600
    close = pd.Series(np.exp(np.cumsum(rng.normal(0, 3e-5, n)) + math.log(1e5)),
                      index=np.arange(1_700_000_100, 1_700_000_100 + n))
    mb = minute_bars(close)
    assert len(mb) >= n // 60 and (mb["high"] >= mb["low"]).all()
    s = StrategyConfig(basis_buffer_bps=0.0, min_sigma_per_sqrt_s=1e-6)
    df = study(close, 900, s, [2.0], ta_against_grid=[None, 0.0], rsi_grid=[None, 80.0])
    assert len(df) == 4
    base = df[df.ta_max_against.isna() & df.rsi_exhaustion.isna()].iloc[0]
    assert (df.gated <= base.gated).all()  # filters can only remove windows
    ind = indicators(mb)
    assert ind["trend_score"].between(-1, 1).all() or ind["trend_score"].isna().any()
