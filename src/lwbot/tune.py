"""Self-tuning: re-fit the distance gate (k_sigma) and the bid cap (max_bid) on recent data.

It also decides whether the 1-minute candlestick filters (trend score, RSI exhaustion; ta.py)
earn their place: every (k, trend filter, RSI filter) combination is replayed, and a filter
is only switched on if that combination wins on the same objective.

Objective = consistent wins. For each k in the grid, replay the last `lookback_days` of
1-second BTC prices (gatestudy) and take the 95% Wilson LOWER bound of the leader's win rate
when the gate opens. A k is usable only if that lower bound clears `min_bid + safety_margin`.
Among usable combinations that still signal at least `min_signals_per_day` times a day:

  objective "consistency" (default): highest win-rate lower bound; expected profit breaks ties
  objective "profit":                most expected profit per day = signals/day * (win rate - bid)

where bid = min(wilson_lo - margin, max_bid_cap).

Then check the bot's own fills: if they are winning less often than they paid
(Wilson upper bound < average fill price, with 20+ fills), step k up once more, because
the live market is picking us off harder than the replay can see.

The result goes to `tuned.yaml` (loaded over config.yaml) and logs/tune_history.csv.
This is rule-based parameter tuning on purpose: with a 90%+ win-rate strategy a loss is
rare, and anything that refits many parameters after two losses will chase noise.
"""
from __future__ import annotations

import datetime as dt
import logging
import math
from pathlib import Path

import pandas as pd
import yaml

from .config import Config
from .report import wilson

log = logging.getLogger(__name__)


def _opt(v):
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else float(v)


def choose(df: pd.DataFrame, cfg: Config, days: float) -> dict | None:
    t, s = cfg.tune, cfg.strategy
    best = None
    for _, r in df.iterrows():
        if r.gated < t.min_gated or math.isnan(r.wilson_lo_first):
            continue
        bid = math.floor((min(r.wilson_lo_first - t.safety_margin, t.max_bid_cap)) * 100) / 100
        if bid < s.min_bid:
            continue
        per_day = r.gated / days
        if per_day < t.min_signals_per_day:
            continue
        profit = per_day * (r.win_rate_first - bid)  # expected $ per share per day
        # "consistency": highest worst-case win rate first, profit breaks ties
        score = (round(r.wilson_lo_first, 3), profit) if t.objective == "consistency" else (profit,)
        if best is None or score > best["_key"]:
            best = dict(k_sigma=float(r.k), max_bid=round(bid, 2), _key=score,
                        expected_profit_per_day_per_share=float(profit),
                        ta_max_against=_opt(r.get("ta_max_against")),
                        rsi_exhaustion=_opt(r.get("rsi_exhaustion")),
                        wilson_lo=float(r.wilson_lo_first), win_rate=float(r.win_rate_first),
                        gated_per_day=float(per_day))
    if best:
        best.pop("_key")
    return best


def live_penalty(log_dir: str, min_fills: int = 20) -> tuple[bool, str]:
    p = Path(log_dir) / "trades.csv"
    if not p.exists():
        return False, "no live fills yet"
    tr = pd.read_csv(p)
    if len(tr) < min_fills:
        return False, f"{len(tr)} fills (< {min_fills})"
    won = tr["won"].astype(str).str.lower().isin(["true", "1"])
    lo, hi = wilson(int(won.sum()), len(tr))
    avg = float(tr["fill_price"].mean())
    return hi < avg, f"own fills: win {won.mean():.2%} (CI hi {hi:.2%}) vs avg price {avg:.4f}"


def retrain(cfg: Config, config_path: str = "config.yaml", reason: str = "manual",
            end: dt.date | None = None, studied: pd.DataFrame | None = None) -> dict:
    from .gatestudy import run as gate_run

    end = end or (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1))
    start = end - dt.timedelta(days=cfg.tune.lookback_days - 1)
    df = studied if studied is not None else gate_run(
        start.isoformat(), end.isoformat(), cfg.window_len, cfg.strategy, cfg.data_dir,
        cfg.tune.k_grid, cfg.vol_halflife_s, cfg.tune.ta_against_grid,
        cfg.tune.rsi_exhaustion_grid)
    pick = choose(df, cfg, cfg.tune.lookback_days)
    result: dict = dict(ts=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                        reason=reason, old_k=cfg.strategy.k_sigma, old_max_bid=cfg.strategy.max_bid)
    if pick is None:
        # Nothing clears the bar: stay maximally conservative rather than guess.
        k = max(cfg.tune.k_grid)
        result.update(k_sigma=k, max_bid=cfg.strategy.min_bid,
                      ta_max_against=cfg.strategy.ta_max_against,
                      rsi_exhaustion=cfg.strategy.rsi_exhaustion, note="no k cleared the bar; "
                      "using the strictest gate and the lowest bid")
    else:
        result.update(pick)
        result["note"] = "replay fit"
    penal, why = live_penalty(cfg.log_dir)
    if penal:
        bigger = [k for k in cfg.tune.k_grid if k > result["k_sigma"]]
        if bigger:
            result["k_sigma"] = bigger[0]
        result["note"] += f"; live penalty ({why})"
    result["live_check"] = why

    tuned_path = Path(config_path).parent / cfg.tune.tuned_file
    tuned_path.write_text(yaml.safe_dump({"strategy": {"k_sigma": result["k_sigma"],
                                                       "max_bid": result["max_bid"],
                                                       "ta_max_against": result["ta_max_against"],
                                                       "rsi_exhaustion": result["rsi_exhaustion"]},
                                          "fitted": result}, sort_keys=False), encoding="utf-8")
    hist = Path(cfg.log_dir) / "tune_history.csv"
    hist.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([result]).to_csv(hist, mode="a", header=not hist.exists(), index=False)
    log.info("retrained (%s): k_sigma %.2f -> %.2f, max_bid %.2f -> %.2f, TA trend filter=%s, "
             "RSI exhaustion=%s  [%s]", reason, result["old_k"], result["k_sigma"],
             result["old_max_bid"], result["max_bid"], result["ta_max_against"],
             result["rsi_exhaustion"], result["note"])
    return result

