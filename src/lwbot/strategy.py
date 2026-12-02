"""Late-window favorite, maker-only, distance-gated.

In the last `quote_start_s` seconds of a window (until `quote_stop_s` before the close),
rest a post-only bid at 90-96c on the side that is currently winning, but only when:

  1. Distance gate. The reference price is far enough from the strike that a reversal
     is unlikely in the time left:
         |ln(S / K)| > k * sigma_1s * sqrt(tau) + basis_buffer
  2. Flow filter. Recent Coinbase taker flow is not running hard against that side.
     Optional 1-minute candlestick filters (trend score, RSI exhaustion; see ta.py).
  3. Market agreement. The Polymarket book also has that side as a clear favorite.
  4. Edge. The model probability beats the bid by at least `min_edge`
     (maker orders pay no fee, so edge = P(win) - price).

Everything here is a pure function so it can be unit-tested and reused by the
historical gate study.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .config import StrategyConfig
from .ta import TAState, ta_blocks

TICK = 0.01


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def floor_tick(p: float) -> float:
    return math.floor(p / TICK + 1e-9) * TICK


@dataclass
class Book:
    """Top of book for the Up side. Down prices are complements."""

    up_bid: float
    up_ask: float

    @property
    def down_bid(self) -> float:
        return round(1.0 - self.up_ask, 4)

    @property
    def down_ask(self) -> float:
        return round(1.0 - self.up_bid, 4)

    def bid(self, side: str) -> float:
        return self.up_bid if side == "up" else self.down_bid

    def ask(self, side: str) -> float:
        return self.up_ask if side == "up" else self.down_ask

    def mid(self, side: str) -> float:
        return (self.bid(side) + self.ask(side)) / 2


@dataclass
class Snapshot:
    tau_s: float           # seconds until the window closes
    strike: float          # opening reference price
    spot: float            # current reference price
    sigma: float           # volatility per sqrt(second) of log price
    flow: float = 0.0      # taker-flow imbalance in [-1, 1] (+ = buying)
    flow_vol: float = 0.0  # BTC volume behind `flow`
    book: Book | None = None
    ta: TAState | None = None  # 1-minute candlestick indicators


@dataclass
class Decision:
    quote: bool
    reason: str
    side: str | None = None
    price: float | None = None
    p_win: float | None = None
    z: float | None = None
    joined: bool = False   # True if our price equals the existing best bid (back of queue)


def gate(snap: Snapshot, s: StrategyConfig) -> tuple[str | None, float, float, str]:
    """Distance gate only. Returns (side, z, p_win, reason); side is None if it fails."""
    sigma = max(snap.sigma or 0.0, s.min_sigma_per_sqrt_s)
    d = math.log(snap.spot / snap.strike)
    if d == 0:
        return None, 0.0, 0.5, "at strike"
    side = "up" if d > 0 else "down"
    buffer = s.basis_buffer_bps / 1e4
    scale = sigma * math.sqrt(max(snap.tau_s, 1e-9))
    z = abs(d) / scale
    if abs(d) <= s.k_sigma * scale + buffer:
        return None, z, norm_cdf(z), f"distance gate (z={z:.2f} < k={s.k_sigma})"
    # Probability the leader holds: discount the basis buffer from the distance.
    p_win = norm_cdf((abs(d) - buffer) / scale)
    return side, z, p_win, "ok"


def evaluate(snap: Snapshot, s: StrategyConfig) -> Decision:
    if snap.tau_s > s.quote_start_s:
        return Decision(False, "too early")
    if snap.tau_s <= s.quote_stop_s:
        return Decision(False, "past quote cutoff")
    side, z, p_win, why = gate(snap, s)
    if side is None:
        return Decision(False, why, z=z)
    toward = snap.flow if side == "up" else -snap.flow
    if snap.flow_vol >= s.ofi_min_volume_btc and toward < -s.ofi_max_against:
        return Decision(False, f"flow against {side} ({toward:+.2f})", side=side, z=z)
    why_ta = ta_blocks(side, snap.ta, s.ta_max_against, s.rsi_exhaustion)
    if why_ta:
        return Decision(False, why_ta, side=side, z=z)
    if snap.book is None:
        return Decision(False, "no book", side=side, z=z)
    bid, ask = snap.book.bid(side), snap.book.ask(side)
    if bid < s.min_book_bid:
        return Decision(False, f"market disagrees ({side} bid {bid:.2f})", side=side, z=z)
    price = min(bid + TICK, ask - TICK, s.max_bid, p_win - s.min_edge)
    price = floor_tick(price + 1e-9)
    if price < s.min_bid:
        return Decision(False, f"price {price:.2f} below min_bid", side=side, z=z, p_win=p_win)
    return Decision(True, "quote", side, round(price, 2), p_win, z, joined=price <= bid + 1e-9)


def paper_fill(order_price: float, joined: bool, book: Book, side: str) -> bool:
    """Conservative paper fill: someone must be willing to sell at our price.

    If we improved the best bid we are first in line, so an ask at or below our price fills us.
    If we joined an existing bid we are at the back of the queue, so require the whole level to
    be consumed: the best bid falls below our price while the ask sits within a tick of it
    (selling pressure, not just cancellations).
    """
    ask, bid = book.ask(side), book.bid(side)
    if not joined:
        return ask <= order_price + 1e-9
    return bid < order_price - 1e-9 and ask <= order_price + TICK + 1e-9
