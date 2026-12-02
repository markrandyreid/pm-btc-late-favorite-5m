"""Validation report from the bot's own logs.

The strategy only has an edge if the realized win rate beats the average fill price,
and the per-fill P&L's 95% confidence interval excludes zero. Don't size up before
`min_fills` (default 200) fills pass that test.
"""
from __future__ import annotations

import math
from pathlib import Path

import pandas as pd


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 1.0
    p = k / n
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return c - h, c + h


def _bool(s: pd.Series) -> pd.Series:
    return s.astype(str).str.lower().isin(["true", "1"])


def build(log_dir: str = "logs", min_fills: int = 200) -> str:
    d = Path(log_dir)
    out: list[str] = []
    tp = d / "trades.csv"
    if not tp.exists():
        return f"No trades yet ({tp} not found). Run the bot in paper mode first."
    t = pd.read_csv(tp)
    t["won"] = _bool(t["won"])
    n, k = len(t), int(t["won"].sum())
    avg_px = float(t["fill_price"].mean())
    lo, hi = wilson(k, n)
    pnl = t["pnl"].astype(float)
    per_share = pnl / t["shares"]
    m = float(per_share.mean())
    se = float(per_share.std(ddof=1) / math.sqrt(n)) if n > 1 else float("nan")
    out += [
        f"Fills: {n}   (modes: {', '.join(sorted(t['mode'].astype(str).unique()))})",
        f"Win rate: {k/n:.2%}   95% CI [{lo:.2%}, {hi:.2%}]",
        f"Average fill price: {avg_px:.4f}   -> break-even win rate {avg_px:.2%}",
        f"Edge per share: {m:+.4f}   95% CI [{m - 1.96*se:+.4f}, {m + 1.96*se:+.4f}]",
        f"Total P&L: {pnl.sum():+.2f}   worst trade {pnl.min():+.2f}   best {pnl.max():+.2f}",
        f"Avg model p_win at fill: {t['p_win'].astype(float).mean():.4f}",
    ]
    if n >= 2:
        out.append("By fill price:")
        for px, g in t.groupby(t["fill_price"].round(2)):
            out.append(f"  {px:.2f}: n={len(g):4d}  win={g['won'].mean():.2%}  "
                       f"pnl={g['pnl'].sum():+.2f}")

    if "ta_trend" in t and t["ta_trend"].notna().any():
        tt = pd.to_numeric(t["ta_trend"], errors="coerce")
        agree = tt * t["side"].map({"up": 1, "down": -1})
        out.append("By 1-minute trend at fill (trend toward our side):")
        for name, g in [("with trend (>0.25)", t[agree > 0.25]),
                        ("neutral", t[agree.between(-0.25, 0.25)]),
                        ("against trend (<-0.25)", t[agree < -0.25])]:
            if len(g):
                out.append(f"  {name:24s} n={len(g):4d}  win={g['won'].mean():.2%}  "
                           f"pnl={g['pnl'].sum():+.2f}")

    mp = d / "markouts.csv"
    if mp.exists():
        mk = pd.read_csv(mp)
        mk["move"] = mk["mid"].astype(float) - mk["fill_price"].astype(float)
        out.append("Adverse selection (our side's mid minus fill price; negative = picked off):")
        for h, g in mk.groupby("horizon_s"):
            out.append(f"  +{h}s: mean {g['move'].mean():+.4f}  (n={len(g)})")

    wp = d / "windows.csv"
    if wp.exists():
        w = pd.read_csv(wp)
        w = w[w["quoted_side"].notna()]
        if len(w):
            w["filled"] = _bool(w["filled"])
            w["side_won"] = _bool(w["up_won"]) == (w["quoted_side"] == "up")
            f, u = w[w["filled"]], w[~w["filled"]]
            out.append(f"Quoted windows: {len(w)}  fill rate {len(f)/len(w):.1%}")
            if len(f) and len(u):
                out.append(f"  side won when FILLED: {f['side_won'].mean():.2%}   "
                           f"when NOT filled: {u['side_won'].mean():.2%}  "
                           "(a big gap = adverse selection)")

    passed = n >= min_fills and lo > avg_px and (m - 1.96 * se) > 0
    out.append("")
    out.append(f"Validation gate ({min_fills}+ fills, win-rate CI above avg price, edge CI > 0): "
               + ("PASSED" if passed else "NOT YET"))
    return "\n".join(out)
