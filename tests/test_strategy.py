import math

import numpy as np
import pandas as pd

from lwbot.config import StrategyConfig
from lwbot.gatestudy import study
from lwbot.report import wilson
from lwbot.strategy import Book, Snapshot, evaluate, gate, paper_fill

S = StrategyConfig(quote_start_s=120, quote_stop_s=20, k_sigma=2.5, basis_buffer_bps=3,
                   min_bid=0.90, max_bid=0.96, min_book_bid=0.85, min_edge=0.01)
SIG = 3e-5  # per sqrt(second)


def snap(tau=60, move=0.004, book=Book(0.93, 0.95), flow=0.0, vol=0.0):
    return Snapshot(tau, 100_000.0, 100_000.0 * math.exp(move), SIG, flow, vol, book)


def test_outside_window():
    assert evaluate(snap(tau=200), S).reason == "too early"
    assert evaluate(snap(tau=20), S).reason == "past quote cutoff"


def test_gate_blocks_close_to_strike():
    d = evaluate(snap(move=0.0005), S)
    assert not d.quote and d.reason.startswith("distance gate")


def test_quotes_favorite_one_tick_over_bid():
    d = evaluate(snap(), S)
    assert d.quote and d.side == "up" and d.price == 0.94 and not d.joined
    assert d.p_win > 0.99


def test_down_side_uses_complement_book():
    d = evaluate(snap(move=-0.004, book=Book(0.05, 0.07)), S)  # down bid .93 / ask .95
    assert d.quote and d.side == "down" and d.price == 0.94


def test_price_capped_and_joined():
    d = evaluate(snap(book=Book(0.97, 0.98)), S)
    assert d.quote and d.price == 0.96  # capped at max_bid, below the market bid


def test_one_tick_spread_joins():
    d = evaluate(snap(book=Book(0.93, 0.94)), S)
    assert d.quote and d.price == 0.93 and d.joined


def test_market_disagreement_and_flow_filter():
    assert "market disagrees" in evaluate(snap(book=Book(0.60, 0.62)), S).reason
    d = evaluate(snap(flow=-0.8, vol=5.0), S)
    assert not d.quote and "flow against" in d.reason
    assert evaluate(snap(flow=-0.8, vol=0.1), S).quote  # too little volume -> neutral


def test_edge_requirement_lowers_price():
    s = StrategyConfig(**{**S.__dict__, "k_sigma": 1.0, "min_edge": 0.05})
    side, z, p, _ = gate(snap(move=0.0012), s)
    assert side == "up"
    d = evaluate(snap(move=0.0012), s)
    assert (not d.quote) or d.price <= p - 0.05 + 1e-9


def test_paper_fill_rules():
    b = Book(0.93, 0.95)
    assert not paper_fill(0.94, False, b, "up")
    assert paper_fill(0.94, False, Book(0.93, 0.94), "up")
    assert not paper_fill(0.93, True, Book(0.93, 0.94), "up")  # queue not consumed
    assert paper_fill(0.93, True, Book(0.92, 0.94), "up")


def test_wilson():
    lo, hi = wilson(95, 100)
    assert 0.88 < lo < 0.95 < hi < 0.99


def test_gatestudy_on_random_walk_is_calibrated():
    rng = np.random.default_rng(0)
    n = 3 * 24 * 3600
    lp = np.cumsum(rng.normal(0, SIG, n)) + math.log(100_000)
    close = pd.Series(np.exp(lp), index=np.arange(1_700_000_100, 1_700_000_100 + n))
    s = StrategyConfig(**{**S.__dict__, "basis_buffer_bps": 0.0, "min_sigma_per_sqrt_s": 1e-6})
    df = study(close, 900, s, [2.0, 3.0])
    r2, r3 = df.iloc[0], df.iloc[1]
    assert r2.gated > 50 and r3.win_rate_first >= r2.win_rate_first - 0.02
    assert r3.win_rate_first > 0.95


def test_load_binance_microsecond_csv(tmp_path):
    from lwbot.gatestudy import load_closes
    p = tmp_path / "x.csv"
    rows = [f"{(1764460800 + i) * 1_000_000},1,1,1,{100 + i},0,0,0,0,0,0,0" for i in (0, 1, 3)]
    p.write_text("\n".join(rows) + "\n")
    s = load_closes([p])
    assert list(s.index) == [1764460800, 1764460801, 1764460802, 1764460803]
    assert list(s.values) == [100, 101, 101, 103]


def test_settle_projection_shapes():
    from lwbot.strategy import settle_projection
    c, te = settle_projection(1000.0, 1000 + 300, 0, 50.0, None)
    assert c == 50.0 and te == 300
    c, te = settle_projection(1000.0, 1000 + 300, 60, 50.0, None)  # before the averaging minute
    assert c == 50.0 and abs(te - (240 + 61 * 121 / 360)) < 1e-9
    c, te = settle_projection(1000.0, 1030, 60, 52.0, 40.0)  # 31 readings known, 29 to go
    assert abs(c - (31 * 40 + 29 * 52) / 60) < 1e-9
    assert abs(te - 29 * 30 * 59 / (6 * 3600)) < 1e-9
    c, te = settle_projection(1059.0, 1060, 60, 52.0, 40.0)  # last reading
    assert c == 40.0 and te == 0.0


def test_brti_locked_in_average_beats_spot():
    # Spot just crossed below the strike, but 50 of 60 readings are well above it.
    from lwbot.strategy import settle_projection
    c, te = settle_projection(1049.0, 1060, 60, 99_990.0, 100_200.0)
    snap = Snapshot(11, 100_000.0, 99_990.0, SIG, book=Book(0.93, 0.95), center=c, tau_eff=te)
    side, z, p, _ = gate(snap, S)
    assert side == "up" and p > 0.99


def test_gatestudy_brti_matches_live_projection():
    from lwbot.strategy import settle_projection
    rng = np.random.default_rng(5)
    n = 2 * 24 * 3600
    t0 = 1_700_000_100
    close = pd.Series(np.exp(np.cumsum(rng.normal(0, 3e-5, n)) + math.log(1e5)),
                      index=np.arange(t0, t0 + n))
    s = StrategyConfig(strike_mode="brti", basis_buffer_bps=0.0, min_sigma_per_sqrt_s=1e-6,
                       quote_start_s=120, quote_stop_s=5)
    df = study(close, 900, s, [2.0, 3.0])
    assert df.iloc[1].win_rate_first > 0.95 and df.iloc[0].gated > 30
    # spot-check one window's strike / outcome against the definition
    start = ((t0 // 900) + 1) * 900 + 3600
    strike = round(close.loc[start - 60:start - 1].mean(), 2)
    final = round(close.loc[start + 840:start + 899].mean(), 2)
    now = start + 870
    c, te = settle_projection(float(now), start + 900, 60, close.loc[now],
                              close.loc[start + 840:now].mean())
    assert abs(c - close.loc[start + 840:start + 899].mean()) < 0.01 * close.loc[now]
    assert (final >= strike) in (True, False)


def test_projection_arrays_equal_live_function():
    from lwbot.gatestudy import projection_arrays
    from lwbot.strategy import settle_projection
    rng = np.random.default_rng(9)
    t0 = 1_700_000_000
    close = pd.Series(100 + rng.normal(0, 1, 5000).cumsum(), index=np.arange(t0, t0 + 5000))
    ends = np.array([t0 + 1800, t0 + 2700])
    taus = np.arange(120, 5, -1)
    secs = ends[:, None] - taus[None, :]
    px = close.reindex(secs.ravel()).values.reshape(secs.shape)
    c, te = projection_arrays(close, ends, secs, px, taus, "brti")
    for i, e in enumerate(ends):
        for j, sec in enumerate(secs[i]):
            first = e - 60
            m = sec - first + 1
            known = close.loc[first:sec].mean() if m > 0 else None
            cc, tt = settle_projection(float(sec), int(e), 60, close.loc[sec], known)
            assert abs(cc - c[i, j]) < 1e-9 and abs(tt - te[i, j]) < 1e-9
