"""Append-only CSV logs. Everything needed to validate the strategy is written here.

logs/ticks.csv     every evaluation inside the quote window (for gate calibration)
logs/orders.csv    every place / cancel / fill event
logs/trades.csv    one row per filled position, written at settlement
logs/windows.csv   every window we quoted in, with its outcome (filled or not)
logs/markouts.csv  our side's mid 5 s and 30 s after each fill (adverse selection)
"""
from __future__ import annotations

import csv
from pathlib import Path

HEADERS = {
    "ticks": ["ts", "window_start", "tau_s", "strike", "spot", "center", "sigma", "z", "flow", "flow_vol",
              "up_bid", "up_ask", "ta_trend", "ta_rsi", "decision", "side", "price", "p_win"],
    "orders": ["ts", "window_start", "slug", "mode", "event", "side", "price", "shares",
               "order_id", "note"],
    "trades": ["window_start", "timeframe", "slug", "mode", "side", "shares", "fill_price",
               "p_win", "z", "won", "pnl", "fill_ts", "tau_at_fill", "ta_trend", "ta_rsi"],
    "windows": ["window_start", "slug", "strike", "close_ref", "up_won", "quoted_side",
                "quoted_price", "filled", "source"],
    "markouts": ["fill_ts", "window_start", "side", "fill_price", "horizon_s", "mid"],
}


class Journal:
    def __init__(self, log_dir: str):
        self.dir = Path(log_dir)
        self.dir.mkdir(parents=True, exist_ok=True)

    def path(self, name: str) -> Path:
        return self.dir / f"{name}.csv"

    def write(self, name: str, row: dict) -> None:
        p = self.path(name)
        new = not p.exists()
        with p.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=HEADERS[name], extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow({k: _fmt(v) for k, v in row.items()})


def _fmt(v):
    if isinstance(v, float):
        return f"{v:.8g}"
    return v
