import pandas as pd

from lwbot.bot import Bot
from lwbot.config import Config, RiskConfig, StrategyConfig
from lwbot.feed import CoinbaseFeed
from lwbot.strategy import Book

T0 = 1_700_000_100 // 900 * 900 + 900  # a 15m window start


class FakePM:
    def __init__(self):
        self.book_ = Book(0.93, 0.95)

    def find_market(self, w):
        return f"btc-{w.start}"

    def book(self, slug):
        return self.book_

    def settlement(self, slug):
        return None


def make(tmp_path, **risk):
    cfg = Config(timeframe="15m", log_dir=str(tmp_path / "logs"),
                 strategy=StrategyConfig(quote_start_s=120, quote_stop_s=10, k_sigma=2.5),
                 risk=RiskConfig(shares=1, max_cost_usd=1.5, kill_switch_file=str(tmp_path / "STOP"),
                                 max_feed_staleness_s=1e9, **risk))
    feed = CoinbaseFeed()
    feed.seed_sigma = 3e-5
    feed.sigma_per_sqrt_s = lambda now, hl: 3e-5  # isolate the bot logic from vol estimation
    pm = FakePM()
    return Bot(cfg, live=False, exchange=pm, feed=feed, started_at=T0 - 120), pm, feed


def run(bot, feed, prices):
    """prices: dict second -> price; feeds trades then ticks every second."""
    for t in range(T0 - 90, T0 + 900 + 10):
        if t in prices:
            feed.on_trade(t, prices[t], 0.01, True, recv_time=t)
        bot.tick(t + 0.5)


def test_paper_cycle_fill_and_win(tmp_path):
    bot, pm, feed = make(tmp_path)
    prices = {t: 100_000.0 for t in range(T0 - 90, T0 + 700)}
    prices.update({t: 100_500.0 for t in range(T0 + 700, T0 + 911)})
    for t in range(T0 - 90, T0 + 911):
        if t in prices:
            feed.on_trade(t, prices[t], 0.01, True, recv_time=t)
        if t == T0 + 900 - 60:  # someone sells into our 0.94 bid
            pm.book_ = Book(0.93, 0.94)
        bot.tick(t + 0.5)
    trades = pd.read_csv(tmp_path / "logs" / "trades.csv")
    assert len(trades) == 1
    row = trades.iloc[0]
    assert row.side == "up" and row.fill_price == 0.94 and bool(row.won)
    assert abs(row.pnl - 0.06) < 1e-9
    assert abs(bot.risk.state.total_pnl - 0.06) < 1e-9


def test_no_quote_near_strike_and_cancel_at_cutoff(tmp_path):
    bot, pm, feed = make(tmp_path)
    run(bot, feed, {t: 100_000.0 + (t % 3) for t in range(T0 - 90, T0 + 911)})
    assert not (tmp_path / "logs" / "trades.csv").exists()


def test_cancel_when_gate_fails(tmp_path):
    bot, pm, feed = make(tmp_path)
    prices = {t: 100_000.0 for t in range(T0 - 90, T0 + 780)}
    prices.update({t: 100_500.0 for t in range(T0 + 780, T0 + 800)})   # gate opens
    prices.update({t: 100_010.0 for t in range(T0 + 800, T0 + 911)})   # back near strike
    run(bot, feed, prices)
    orders = pd.read_csv(tmp_path / "logs" / "orders.csv")
    assert list(orders.event)[:2] == ["place", "cancel"]
    assert not (tmp_path / "logs" / "trades.csv").exists()


def test_kill_switch_blocks(tmp_path):
    bot, pm, feed = make(tmp_path)
    (tmp_path / "STOP").write_text("")
    prices = {t: 100_000.0 for t in range(T0 - 90, T0 + 700)}
    prices.update({t: 100_500.0 for t in range(T0 + 700, T0 + 911)})
    run(bot, feed, prices)
    assert not (tmp_path / "logs" / "orders.csv").exists()


def test_started_mid_window_skips(tmp_path):
    bot, pm, feed = make(tmp_path)
    bot.started_at = T0 + 10
    prices = {t: 100_000.0 for t in range(T0 - 90, T0 + 700)}
    prices.update({t: 100_500.0 for t in range(T0 + 700, T0 + 911)})
    run(bot, feed, prices)
    assert not (tmp_path / "logs" / "orders.csv").exists()


def test_feed_sigma_and_flow():
    feed = CoinbaseFeed()
    import numpy as np
    rng = np.random.default_rng(1)
    p = 100_000.0
    for t in range(0, 3600):
        p *= float(np.exp(rng.normal(0, 3e-5)))
        feed.on_trade(t, p, 0.1, taker_buy=(t % 4 != 0), recv_time=t)
    sig = feed.sigma_per_sqrt_s(3599, 900)
    assert 2e-5 < sig < 4.5e-5
    flow, vol = feed.flow_imbalance(3599, 20)
    assert abs(flow - 0.5) < 0.11 and abs(vol - 2.0) < 1e-9
    assert feed.price_at(3599) == p


def test_market_rules_block_too_small_order(tmp_path):
    bot, pm, feed = make(tmp_path)
    pm.market_rules = lambda slug: {"min_qty": 5.0, "tick": 0.01}
    prices = {t: 100_000.0 for t in range(T0 - 90, T0 + 700)}
    prices.update({t: 100_500.0 for t in range(T0 + 700, T0 + 911)})
    run(bot, feed, prices)
    assert not (tmp_path / "logs" / "orders.csv").exists()
    assert "below the market minimum" in bot.windows[T0].skip


def test_market_rules_fractional_min_and_half_cent_tick_ok(tmp_path):
    bot, pm, feed = make(tmp_path)
    pm.market_rules = lambda slug: {"min_qty": 0.01, "tick": 0.005}
    assert bot._rules_problem("x") is None
    pm.market_rules = lambda slug: {"min_qty": 0.01, "tick": 0.03}
    assert "tick" in bot._rules_problem("x")


def test_load_dotenv(tmp_path, monkeypatch):
    from lwbot.cli import load_dotenv
    monkeypatch.delenv("LW_TEST_A", raising=False)
    monkeypatch.setenv("LW_TEST_B", "keep")
    p = tmp_path / ".env"
    p.write_text('# c\nLW_TEST_A="x=1"\nLW_TEST_B=override\nEMPTY=\n', encoding="utf-8")
    load_dotenv(str(p))
    import os
    assert os.environ["LW_TEST_A"] == "x=1" and os.environ["LW_TEST_B"] == "keep"
    assert "EMPTY" not in os.environ
