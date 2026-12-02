import datetime as dt

import pandas as pd
import yaml

from lwbot.bot import Bot
from lwbot.config import Config, TuneConfig
from lwbot.tune import choose, retrain


def study_df():
    return pd.DataFrame([
        dict(k=2.0, gated=700, wilson_lo_first=0.90, win_rate_first=0.92),  # can't clear 0.90+
        dict(k=3.0, gated=500, wilson_lo_first=0.965, win_rate_first=0.975),
        dict(k=4.0, gated=200, wilson_lo_first=0.985, win_rate_first=0.995),
        dict(k=5.0, gated=10, wilson_lo_first=0.999, win_rate_first=1.0),   # too few
    ])


def test_choose_profit_objective():
    cfg = Config()
    cfg.tune.objective = "profit"
    best = choose(study_df(), cfg, days=7)
    # k=3: bid .95, 500/7 * .025 = 1.79 ; k=4: bid .97, 200/7 * .025 = 0.71
    assert best["k_sigma"] == 3.0 and best["max_bid"] == 0.95


def test_choose_consistency_objective():
    best = choose(study_df(), Config(), days=7)
    assert best["k_sigma"] == 4.0 and best["max_bid"] == 0.97  # k=5 trades too rarely


def test_retrain_writes_override_and_reload(tmp_path):
    cfgp = tmp_path / "config.yaml"
    cfgp.write_text(yaml.safe_dump({"timeframe": "15m", "log_dir": str(tmp_path / "logs"),
                                    "strategy": {"k_sigma": 2.5, "max_bid": 0.96}}))
    cfg = Config.load(cfgp)
    res = retrain(cfg, str(cfgp), "test", end=dt.date(2026, 11, 30), studied=study_df())
    assert res["k_sigma"] == 4.0
    again = Config.load(cfgp)
    assert again.strategy.k_sigma == 4.0 and again.strategy.max_bid == 0.97
    assert (tmp_path / "logs" / "tune_history.csv").exists()


def test_live_penalty_steps_k_up(tmp_path):
    cfgp = tmp_path / "config.yaml"
    logs = tmp_path / "logs"
    logs.mkdir()
    pd.DataFrame({"won": [True] * 18 + [False] * 7, "fill_price": [0.95] * 25}).to_csv(
        logs / "trades.csv", index=False)
    cfgp.write_text(yaml.safe_dump({"log_dir": str(logs)}))
    res = retrain(Config.load(cfgp), str(cfgp), "test", studied=study_df())
    assert res["k_sigma"] == 4.5 and "live penalty" in res["note"]


def test_loss_streak_requests_retrain(tmp_path):
    cfg = Config(log_dir=str(tmp_path / "logs"), tune=TuneConfig(cooldown_s=0))
    bot = Bot(cfg, exchange=object(), feed=object(), started_at=0)
    bot.loss_streak = 2
    bot._maybe_request_retrain(10)
    assert bot.retraining and "2 losses" in bot.retrain_reason
    assert bot._halt_reason(10) == "retraining"


def test_choose_switches_on_ta_filter_when_it_helps():
    df = pd.DataFrame([
        dict(k=3.0, ta_max_against=None, rsi_exhaustion=None, gated=500,
             wilson_lo_first=0.955, win_rate_first=0.965),
        dict(k=3.0, ta_max_against=0.5, rsi_exhaustion=None, gated=450,
             wilson_lo_first=0.975, win_rate_first=0.985),
    ])
    best = choose(df, Config(), days=7)
    assert best["ta_max_against"] == 0.5 and best["rsi_exhaustion"] is None
    assert best["max_bid"] == 0.96
