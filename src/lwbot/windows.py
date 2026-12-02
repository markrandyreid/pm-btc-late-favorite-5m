"""Window arithmetic for 5- and 15-minute Up/Down markets (UTC-aligned)."""
from __future__ import annotations

from dataclasses import dataclass

TIMEFRAMES = {"5m": 300, "15m": 900}


@dataclass(frozen=True)
class Window:
    timeframe: str
    start: int  # unix seconds
    length: int  # seconds

    @property
    def end(self) -> int:
        return self.start + self.length

    def elapsed(self, now: float) -> float:
        return now - self.start

    def remaining(self, now: float) -> float:
        return self.end - now


def current_window(timeframe: str, now: float) -> Window:
    length = TIMEFRAMES[timeframe]
    start = int(now // length) * length
    return Window(timeframe, start, length)
