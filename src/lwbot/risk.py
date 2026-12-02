"""Pre-trade risk checks. Every order, paper or live, passes through here."""
from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass, field

from .config import RiskConfig


@dataclass
class RiskState:
    day: str = ""
    day_pnl: float = 0.0
    total_pnl: float = 0.0
    trades_today: int = 0
    exposure: dict[str, float] = field(default_factory=dict)  # slug -> cost at risk

    def roll_day(self, now: float) -> None:
        d = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%d")
        if d != self.day:
            self.day, self.day_pnl, self.trades_today = d, 0.0, 0


class RiskManager:
    def __init__(self, cfg: RiskConfig):
        self.cfg = cfg
        self.state = RiskState()

    def check(self, slug: str, cost: float, now: float, feed_age_s: float) -> str | None:
        """Return None if an order of `cost` dollars may be placed, else the reason."""
        c, s = self.cfg, self.state
        s.roll_day(now)
        if os.path.exists(c.kill_switch_file):
            return f"kill switch file '{c.kill_switch_file}' present"
        if feed_age_s > c.max_feed_staleness_s:
            return f"price feed stale ({feed_age_s:.1f}s)"
        if s.day_pnl <= -abs(c.max_daily_loss_usd):
            return f"daily loss limit hit ({s.day_pnl:.2f})"
        if s.trades_today >= c.max_trades_per_day:
            return "max trades per day reached"
        if cost > c.max_cost_usd + 1e-9:
            return f"order cost {cost:.2f} exceeds max_cost_usd"
        other = sum(v for k, v in s.exposure.items() if k != slug)
        if other > 0:
            return "another position is still open (one at a time)"
        # Note: one loss at ~95c costs ~$4.75, more than a $3 daily stop. The stop halts
        # trading for the rest of the UTC day after it is hit; it cannot cap a single loss.
        if cost > c.bankroll_usd + s.total_pnl + 1e-9:
            return "not enough bankroll"
        return None

    def reserve(self, slug: str, cost: float) -> None:
        self.state.exposure[slug] = cost

    def release(self, slug: str) -> None:
        self.state.exposure.pop(slug, None)

    def on_fill(self, slug: str, cost: float) -> None:
        self.state.trades_today += 1
        self.state.exposure[slug] = cost

    def on_settle(self, slug: str, pnl: float) -> None:
        self.state.exposure.pop(slug, None)
        self.state.day_pnl += pnl
        self.state.total_pnl += pnl
