"""Paper / live trading loop for one timeframe.

Per window the bot moves through:
    wait for strike -> (idle until quote_start_s) -> QUOTING <-> cancel/requote -> FILLED -> SETTLED
At most one order and one position per window, and one open position at a time overall.

Paper mode (default) uses real Polymarket US books and the live Coinbase feed, and simulates
maker fills conservatively (see strategy.paper_fill). Live mode needs ALL of:
  * `mode: live` in config.yaml
  * `python -m lwbot run --live`
  * LWBOT_LIVE_CONFIRM=I_UNDERSTAND_REAL_MONEY in the environment
  * POLYMARKET_KEY_ID / POLYMARKET_SECRET_KEY
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from .config import Config
from .feed import BRTI_AVG_S, PriceFeed
from .journal import Journal
from .notify import Notifier
from .risk import RiskManager
from .strategy import TICK, Book, Decision, Snapshot, evaluate, paper_fill, settle_projection
from .ta import TAState, latest as ta_latest
from .windows import Window, current_window

log = logging.getLogger(__name__)
SETTLE_GRACE_S = 5          # paper: settle this long after the close
LIVE_SETTLE_GIVEUP_S = 3600  # live: fall back to the feed if no settlement after this long
MARKOUTS = (5, 30)
STATUS_POLL_S = 1.0


@dataclass
class RestingOrder:
    id: str | None
    side: str
    price: float
    shares: int
    joined: bool
    placed_at: float
    p_win: float
    z: float
    last_poll: float = 0.0
    ta: TAState | None = None


@dataclass
class Position:
    side: str
    shares: int
    price: float
    p_win: float
    z: float
    fill_ts: float
    tau: float
    ta: TAState | None = None


@dataclass
class WindowState:
    w: Window
    slug: str | None = None
    strike: float | None = None
    skip: str | None = None
    order: RestingOrder | None = None
    position: Position | None = None
    quoted_side: str | None = None
    quoted_price: float | None = None
    last_reason: str = ""
    markouts_due: list[int] = field(default_factory=lambda: list(MARKOUTS))
    settled: bool = False


class Bot:
    def __init__(self, cfg: Config, live: bool = False, exchange=None, feed=None,
                 started_at: float | None = None, config_path: str = "config.yaml"):
        self.cfg = cfg
        self.config_path = config_path
        self.live = live and cfg.live_allowed()
        if live and not self.live:
            raise SystemExit("Live trading refused: see the README for the four required switches.")
        if exchange is None:
            from .exec_polymarket_us import PolymarketUS
            exchange = PolymarketUS(cfg, authenticated=self.live)
        self.pm = exchange
        self.feed = feed or PriceFeed(cfg.feed_venues)
        self.risk = RiskManager(cfg.risk)
        self.journal = Journal(cfg.log_dir)
        self.windows: dict[int, WindowState] = {}
        self.started_at = time.time() if started_at is None else started_at
        self.mode = "live" if self.live else "paper"
        self.notify = Notifier(f"[lwbot {cfg.timeframe} {self.mode}] ")
        self.loss_streak = 0
        self.last_retrain = self.started_at
        self.retrain_reason: str | None = None   # set when a retrain is due
        self.retraining = False
        self._ta: TAState | None = None
        self._ta_minute = -1

    # ================= main loop =================
    async def run(self) -> None:
        try:
            await self.feed.bootstrap()
        except Exception as e:  # noqa: BLE001
            log.warning("volatility bootstrap failed (%s); waiting for live data", e)
        if self.live:  # clear anything left resting by a previous run that was killed
            try:
                self.pm.cancel_all()
            except Exception as e:  # noqa: BLE001
                log.error("startup cancel_all failed: %s", e)
        feed_task = asyncio.create_task(self.feed.run())
        log.info("started: timeframe=%s mode=%s", self.cfg.timeframe, self.mode.upper())
        self.notify.send(f"started (k={self.cfg.strategy.k_sigma}, max_bid={self.cfg.strategy.max_bid})")
        job: asyncio.Task | None = None
        try:
            while True:
                try:
                    self.tick(time.time())
                except Exception as e:  # noqa: BLE001 - never die with an order resting
                    log.exception("tick error: %s", e)
                if self.retrain_reason and job is None and not self._has_resting_order():
                    job = asyncio.create_task(asyncio.to_thread(self._retrain_job, self.retrain_reason))
                if job is not None and job.done():
                    self._apply_retrain(job)
                    job = None
                await asyncio.sleep(self.cfg.poll_seconds)
        finally:
            feed_task.cancel()
            self.shutdown()

    def shutdown(self) -> None:
        for ws in self.windows.values():
            if ws.order is not None:
                self._cancel(ws, time.time(), "shutdown")
        if self.live:
            try:
                self.pm.cancel_all()
            except Exception as e:  # noqa: BLE001
                log.error("cancel_all on shutdown failed: %s", e)

    # ================= self-tuning =================
    def _has_resting_order(self) -> bool:
        return any(ws.order is not None for ws in self.windows.values())

    def _maybe_request_retrain(self, now: float) -> None:
        t = self.cfg.tune
        if not t.enabled or self.retrain_reason or now - self.last_retrain < t.cooldown_s:
            return
        if t.retrain_after_losses and self.loss_streak >= t.retrain_after_losses:
            self.retrain_reason = f"{self.loss_streak} losses in a row"
        elif t.retrain_every_hours and now - self.last_retrain >= t.retrain_every_hours * 3600:
            self.retrain_reason = "scheduled"
        if self.retrain_reason:
            self.retraining = True  # halts new quotes until the job finishes
            log.info("retrain requested: %s", self.retrain_reason)

    def _retrain_job(self, reason: str) -> dict:
        from .tune import retrain
        return retrain(self.cfg, self.config_path, reason)

    def _apply_retrain(self, job) -> None:
        try:
            res = job.result()
            self.cfg.strategy = Config.load(self.config_path).strategy
            self.notify.send(f"retrained ({res['reason']}): k_sigma {res['old_k']} -> "
                             f"{res['k_sigma']}, max_bid {res['old_max_bid']} -> {res['max_bid']}, "
                             f"TA trend filter {res.get('ta_max_against')}, "
                             f"RSI exhaustion {res.get('rsi_exhaustion')}. "
                             f"{res['note']}")
        except Exception as e:  # noqa: BLE001 - keep the old parameters
            log.exception("retrain failed: %s", e)
            self.notify.send(f"retrain failed, keeping old parameters: {e}")
        self.last_retrain = time.time()
        self.loss_streak = 0
        self.retrain_reason, self.retraining = None, False

    def tick(self, now: float) -> None:
        self.risk.state.roll_day(now)
        self._maybe_request_retrain(now)
        for ws in list(self.windows.values()):
            if ws.w.end <= now:
                self._finish_window(ws, now)
        w = current_window(self.cfg.timeframe, now)
        ws = self.windows.setdefault(w.start, WindowState(w))
        self._run_window(ws, now)
        cutoff = now - 3 * 3600
        self.windows = {k: v for k, v in self.windows.items()
                        if k >= cutoff or (v.position and not v.settled)}

    # ================= one window =================
    def _run_window(self, ws: WindowState, now: float) -> None:
        s = self.cfg.strategy
        tau = ws.w.end - now
        if ws.skip:
            return
        if ws.strike is None and not self._set_strike(ws, now):
            return
        if ws.position is not None:
            self._markouts(ws, now)
            return
        if tau > s.quote_start_s:
            return
        if tau <= s.quote_stop_s:
            if ws.order is not None:
                self._cancel(ws, now, "quote cutoff")
            return
        if ws.slug is None:
            ws.slug = self.pm.find_market(ws.w)
            if not ws.slug:
                ws.skip = "no market found"
                log.warning("window %s: no Polymarket market found", ws.w.start)
                return
            why = self._rules_problem(ws.slug)
            if why:
                ws.skip = why
                log.warning("window %s: %s", ws.w.start, why)
                return
        try:
            book = self.pm.book(ws.slug)
        except Exception as e:  # noqa: BLE001
            log.warning("book failed: %s", e)
            book = None

        # 1) did the resting order fill?
        if ws.order is not None and self._check_fill(ws, book, now):
            return

        # 2) halt conditions cancel any resting order
        halt = self._halt_reason(now)
        if halt:
            if ws.order is not None:
                self._cancel(ws, now, halt)
            self._note(ws, halt)
            return

        # 3) evaluate the strategy
        if book is None or self.feed.last_price is None:
            return
        sigma = self.feed.sigma_per_sqrt_s(now, self.cfg.vol_halflife_s) or 0.0
        flow, flow_vol = self.feed.flow_imbalance(now, s.ofi_lookback_s)
        center, tau_eff = self._projection(ws, now)
        snap = Snapshot(tau, ws.strike, self.feed.last_price, sigma, flow, flow_vol,
                        self._book_ex_self(book, ws.order), self._ta_state(now), center, tau_eff)
        d = evaluate(snap, s)
        self._log_tick(ws, now, snap, book, d)

        # 4) manage the order
        o = ws.order
        if o is not None:
            moved = d.quote and abs((d.price or 0) - o.price) >= s.requote_ticks * TICK - 1e-9
            if not d.quote or d.side != o.side or moved:
                self._cancel(ws, now, d.reason if not d.quote else f"requote -> {d.price:.2f}")
                if ws.position is not None or not d.quote:
                    return
            else:
                return
        if d.quote:
            self._place(ws, d, now)
        else:
            self._note(ws, d.reason)

    def _projection(self, ws: WindowState, now: float) -> tuple[float, float]:
        """Projected settlement value and effective time left for this window's rule."""
        mode = self.cfg.strategy.strike_mode
        spot = self.feed.last_price
        end = ws.w.end
        if mode == "point":
            return settle_projection(now, end, 0, spot, None)
        # brti and twap60 both settle on the average of the 60 readings before the close
        first = end - BRTI_AVG_S
        m = int(now) - first + 1
        known = self.feed.twap(first, m) if 0 < m <= BRTI_AVG_S else None
        return settle_projection(now, end, BRTI_AVG_S, spot, known)

    def _rules_problem(self, slug: str) -> str | None:
        """Check the market's minimum quantity and tick size against our orders."""
        fn = getattr(self.pm, "market_rules", None)
        if fn is None:
            return None
        try:
            r = fn(slug)
        except Exception as e:  # noqa: BLE001 - don't block trading on a metadata hiccup
            log.warning("could not read market rules for %s: %s", slug, e)
            return None
        shares = self.cfg.risk.shares
        if r.get("min_qty") and shares + 1e-9 < r["min_qty"]:
            return (f"risk.shares={shares} is below the market minimum of {r['min_qty']} "
                    "contracts; raise shares (and max_cost_usd)")
        tick = r.get("tick")
        if tick and abs(round(TICK / tick) * tick - TICK) > 1e-9:
            return f"market tick {tick} doesn't divide the bot's 1c price grid"
        return None

    def _ta_state(self, now: float) -> TAState | None:
        """1-minute indicators, recomputed once per completed bar."""
        minute = int(now) // 60
        if minute != self._ta_minute:
            self._ta_minute = minute
            try:
                self._ta = ta_latest(self.feed.bars_df(now))
            except Exception as e:  # noqa: BLE001
                log.warning("TA failed: %s", e)
                self._ta = None
        return self._ta

    def _set_strike(self, ws: WindowState, now: float) -> bool:
        w = ws.w
        if self.started_at > w.start - 1:
            ws.skip = "bot started mid-window (strike unknown)"
            return False
        mode = self.cfg.strategy.strike_mode
        if mode == "brti":  # average of the 60 readings before the open: known at the open
            if self.started_at > w.start - BRTI_AVG_S - 1:
                ws.skip = "bot started less than a minute before the window (strike unknown)"
                return False
            if now < w.start:
                return False
            ws.strike = self.feed.brti_ref(w.start)
        elif mode == "point":
            if now < w.start + 1:
                return False
            ws.strike = self.feed.price_at(w.start)
        else:
            if now < w.start + 60:
                return False
            ws.strike = self.feed.twap(w.start, 60)
        if ws.strike is None:
            ws.skip = "no feed data at window open"
            return False
        log.info("window %s strike=%.2f (%s)", w.start, ws.strike, self.cfg.strategy.strike_mode)
        return True

    def _halt_reason(self, now: float) -> str | None:
        import os
        r = self.cfg.risk
        if self.retraining:
            return "retraining"
        if os.path.exists(r.kill_switch_file):
            return "kill switch"
        if self.feed.age(now) > r.max_feed_staleness_s:
            return "feed stale"
        if self.risk.state.day_pnl <= -abs(r.max_daily_loss_usd):
            return "daily loss limit"
        return None

    def _book_ex_self(self, book: Book, o: RestingOrder | None) -> Book:
        """In live mode our own bid is in the book; remove it so we don't chase ourselves."""
        if not self.live or o is None or book.bid(o.side) > o.price + 1e-9:
            return book
        if o.side == "up":
            return Book(round(o.price - TICK, 2), book.up_ask)
        return Book(book.up_bid, round(1 - (o.price - TICK), 2))

    # ================= orders =================
    def _place(self, ws: WindowState, d: Decision, now: float) -> None:
        shares = self.cfg.risk.shares
        cost = shares * d.price
        why = self.risk.check(ws.slug, cost, now, self.feed.age(now))
        if why:
            self._note(ws, f"risk: {why}")
            return
        oid = None
        if self.live:
            try:
                oid = self.pm.place_maker(ws.slug, d.side, d.price, shares)
            except Exception as e:  # noqa: BLE001 - e.g. post-only rejection
                log.warning("place failed: %s", e)
                self._order_event(ws, now, "reject", d.side, d.price, shares, None, str(e)[:200])
                return
        ws.order = RestingOrder(oid, d.side, d.price, shares, d.joined, now, d.p_win, d.z,
                                ta=self._ta)
        ws.quoted_side, ws.quoted_price = d.side, d.price
        self.risk.reserve(ws.slug, cost)
        self._order_event(ws, now, "place", d.side, d.price, shares, oid,
                          f"z={d.z:.2f} p={d.p_win:.4f} joined={d.joined}")
        log.info("%s quote %s %s x%d @%.2f (z=%.2f p=%.4f tau=%.0fs)", self.mode.upper(),
                 ws.w.start, d.side, shares, d.price, d.z, d.p_win, ws.w.end - now)

    def _check_fill(self, ws: WindowState, book: Book | None, now: float) -> bool:
        o = ws.order
        if self.live:
            if now - o.last_poll < STATUS_POLL_S:
                return False
            o.last_poll = now
            try:
                st = self.pm.status(o.id, o.side)
            except Exception as e:  # noqa: BLE001
                log.warning("status failed: %s", e)
                return False
            if st.filled > 0:
                if st.state != "ORDER_STATE_FILLED":
                    self._cancel_remote(ws)
                    st = self._final_status(ws, st)
                self._on_fill(ws, st.filled, st.avg_price or o.price, now)
                return True
            if st.state in ("ORDER_STATE_CANCELED", "ORDER_STATE_REJECTED", "ORDER_STATE_EXPIRED"):
                self._order_event(ws, now, "gone", o.side, o.price, o.shares, o.id, st.state)
                self.risk.release(ws.slug)
                ws.order = None
            return False
        if book is not None and paper_fill(o.price, o.joined, book, o.side):
            self._on_fill(ws, o.shares, o.price, now)
            return True
        return False

    def _on_fill(self, ws: WindowState, shares: int, price: float, now: float) -> None:
        o = ws.order
        ws.position = Position(o.side, shares, price, o.p_win, o.z, now, ws.w.end - now, o.ta)
        ws.order = None
        self.risk.on_fill(ws.slug, shares * price)
        self._order_event(ws, now, "fill", o.side, price, shares, o.id, "")
        log.info("%s FILLED %s %s x%d @%.2f (tau=%.0fs)", self.mode.upper(), ws.w.start, o.side,
                 shares, price, ws.w.end - now)
        self.notify.send(f"filled {o.side} x{shares} @{price:.2f}, {ws.w.end - now:.0f}s left")

    def _cancel(self, ws: WindowState, now: float, reason: str) -> None:
        o = ws.order
        if o is None:
            return
        if self.live:
            self._cancel_remote(ws)
            st = self._final_status(ws, None)
            if st is not None and st.filled > 0:  # filled before the cancel landed
                self._on_fill(ws, st.filled, st.avg_price or o.price, now)
                return
        self._order_event(ws, now, "cancel", o.side, o.price, o.shares, o.id, reason)
        self.risk.release(ws.slug)
        ws.order = None

    def _cancel_remote(self, ws: WindowState) -> None:
        try:
            self.pm.cancel(ws.order.id, ws.slug)
        except Exception as e:  # noqa: BLE001 - may already be filled or cancelled
            log.warning("cancel failed (%s); falling back to cancel_all for slug", e)
            try:
                self.pm.cancel_all([ws.slug])
            except Exception as e2:  # noqa: BLE001
                log.error("cancel_all failed: %s", e2)

    def _final_status(self, ws: WindowState, fallback):
        try:
            return self.pm.status(ws.order.id, ws.order.side)
        except Exception as e:  # noqa: BLE001
            log.error("could not read final order status: %s", e)
            return fallback

    # ================= markouts & settlement =================
    def _markouts(self, ws: WindowState, now: float) -> None:
        p = ws.position
        due = [h for h in ws.markouts_due if now >= p.fill_ts + h]
        if not due or now >= ws.w.end:
            return
        try:
            book = self.pm.book(ws.slug)
        except Exception:  # noqa: BLE001
            return
        if book is None:
            return
        for h in due:
            self.journal.write("markouts", dict(fill_ts=int(p.fill_ts), window_start=ws.w.start,
                                                side=p.side, fill_price=p.price, horizon_s=h,
                                                mid=book.mid(p.side)))
            ws.markouts_due.remove(h)

    def _finish_window(self, ws: WindowState, now: float) -> None:
        if ws.settled:
            return
        if ws.order is not None:
            self._cancel(ws, now, "window closed")
        if ws.position is None and ws.quoted_side is None:
            ws.settled = True
            return
        up_won, close_ref, source = self._outcome(ws, now)
        if up_won is None:
            return  # try again next tick
        ws.settled = True
        p = ws.position
        self.journal.write("windows", dict(window_start=ws.w.start, slug=ws.slug, strike=ws.strike,
                                           close_ref=close_ref, up_won=up_won,
                                           quoted_side=ws.quoted_side,
                                           quoted_price=ws.quoted_price,
                                           filled=p is not None, source=source))
        if p is None:
            return
        won = up_won if p.side == "up" else not up_won
        for h in ws.markouts_due:  # fill too close to the end: mark at the settled value
            self.journal.write("markouts", dict(fill_ts=int(p.fill_ts), window_start=ws.w.start,
                                                side=p.side, fill_price=p.price, horizon_s=h,
                                                mid=1.0 if won else 0.0))
        pnl = (p.shares if won else 0) - p.shares * p.price  # maker: no fee
        was_halted = self.risk.state.day_pnl <= -abs(self.cfg.risk.max_daily_loss_usd)
        self.risk.on_settle(ws.slug, pnl)
        self.loss_streak = 0 if won else self.loss_streak + 1
        self.notify.send(f"{'WIN' if won else 'LOSS'} {p.side} x{p.shares} @{p.price:.2f} "
                         f"pnl {pnl:+.2f} | day {self.risk.state.day_pnl:+.2f} | "
                         f"total {self.risk.state.total_pnl:+.2f} | loss streak {self.loss_streak}")
        if not was_halted and self.risk.state.day_pnl <= -abs(self.cfg.risk.max_daily_loss_usd):
            self.notify.send("daily loss limit hit: no new orders until 00:00 UTC")
        self.journal.write("trades", dict(window_start=ws.w.start, timeframe=self.cfg.timeframe,
                                          slug=ws.slug, mode=self.mode, side=p.side,
                                          shares=p.shares, fill_price=p.price, p_win=p.p_win,
                                          z=p.z, won=won, pnl=pnl, fill_ts=int(p.fill_ts),
                                          tau_at_fill=round(p.tau, 1),
                                          ta_trend=round(p.ta.trend_score, 3) if p.ta else "",
                                          ta_rsi=round(p.ta.rsi, 1) if p.ta else ""))
        log.info("SETTLED %s %s won=%s pnl=%+.2f day=%+.2f total=%+.2f", ws.w.start, p.side, won,
                 pnl, self.risk.state.day_pnl, self.risk.state.total_pnl)

    def _outcome(self, ws: WindowState, now: float) -> tuple[bool | None, float | None, str]:
        w = ws.w
        if self.live and ws.position is not None:
            s = self.pm.settlement(ws.slug)
            if s is not None:
                return s >= 0.5, None, "polymarket"
            if now < w.end + LIVE_SETTLE_GIVEUP_S:
                return None, None, ""
        if now < w.end + SETTLE_GRACE_S:
            return None, None, ""
        mode = self.cfg.strategy.strike_mode
        if mode == "point":
            close = self.feed.price_at(w.end)
        elif mode == "brti":
            close = self.feed.brti_ref(w.end)
        else:
            close = self.feed.twap(w.end - 60, 60)
        if close is None or ws.strike is None:
            log.error("window %s: cannot determine outcome; marking as loss", w.start)
            return (ws.position.side == "down") if ws.position else False, None, "unknown"
        if mode == "brti":  # Polymarket rounds both values to the cent
            close, strike = round(close, 2), round(ws.strike, 2)
            return close >= strike, close, "feed"
        return close >= ws.strike, close, "feed"

    # ================= logging =================
    def _note(self, ws: WindowState, reason: str) -> None:
        if reason != ws.last_reason:
            log.debug("window %s: %s", ws.w.start, reason)
            ws.last_reason = reason

    def _order_event(self, ws, now, event, side, price, shares, oid, note) -> None:
        self.journal.write("orders", dict(ts=round(now, 2), window_start=ws.w.start, slug=ws.slug,
                                          mode=self.mode, event=event, side=side, price=price,
                                          shares=shares, order_id=oid or "", note=note))

    def _log_tick(self, ws, now, snap: Snapshot, book: Book, d: Decision) -> None:
        self.journal.write("ticks", dict(ts=round(now, 2), window_start=ws.w.start,
                                         tau_s=round(snap.tau_s, 1), strike=snap.strike,
                                         spot=snap.spot, center=snap.center, sigma=snap.sigma,
                                         z=d.z or 0.0,
                                         flow=round(snap.flow, 3), flow_vol=round(snap.flow_vol, 4),
                                         up_bid=book.up_bid, up_ask=book.up_ask,
                                         ta_trend=round(snap.ta.trend_score, 3) if snap.ta else "",
                                         ta_rsi=round(snap.ta.rsi, 1) if snap.ta else "",
                                         decision=d.reason, side=d.side or "", price=d.price or "",
                                         p_win=d.p_win or ""))
