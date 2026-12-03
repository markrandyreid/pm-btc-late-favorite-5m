"""Polymarket US (CFTC-regulated) adapter on the official `polymarket-us` SDK.

US residents must trade on Polymarket US, not the international CLOB.
Keys: https://polymarket.us/developer (after KYC) -> POLYMARKET_KEY_ID / POLYMARKET_SECRET_KEY.

From the Polymarket US API docs (docs.polymarket.us, Orders API overview):
  * price.value is ALWAYS the long-side (Up) price, whatever the intent, so buying Down
    at 0.94 is sent as BUY_SHORT with price 0.06 (config short_price_convention: long_side);
  * each market sets its own minimumTradeQty (in contracts, can be fractional, e.g. 0.01)
    and orderPriceMinTickSize; a mis-ticked price is rejected, not rounded;
  * participateDontInitiate=true makes an order maker-only (rejected if it would match).
The bot reads minimumTradeQty / orderPriceMinTickSize per market (market_rules) and skips a
window whose rules its order wouldn't meet. `python -m lwbot check` prints them.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any

from .config import Config
from .strategy import Book
from .windows import Window

log = logging.getLogger(__name__)


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _px(level: dict[str, Any]) -> float:
    return float(level["px"]["value"])


class Blocked(Exception):
    """Polymarket / Cloudflare refused the request (rate limit), or we're pausing after one."""


def _is_block(e: Exception) -> bool:
    """HTTP 429, or Cloudflare's 'Access denied' / error 1015 page (rate limiting by IP)."""
    status = getattr(getattr(e, "response", None), "status_code", None)
    text = str(e)[:4000].lower()
    return status == 429 or "error 1015" in text or "error-1015" in text or (
        "cloudflare" in text and "access denied" in text) or "rate limit exceeded" in text


class BlockGuard:
    """After a block, pause API calls (1 s, doubling to 8 s while blocks keep coming, as the
    Polymarket US docs advise) and keep a running count in logs/blocks.json for the Slack monitor."""

    BASE_S, MAX_S, STREAK_WINDOW_S = 1.0, 8.0, 15.0

    def __init__(self, path: str | None):
        self.path = path
        self.until = 0.0
        self.pause = 0.0
        self.last = 0.0
        self.stats = {"total": 0, "day": "", "today": 0, "last_ts": None}
        if path and os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    self.stats.update(json.load(f))
            except (OSError, ValueError):
                pass

    def check(self, what: str) -> None:
        left = self.until - time.time()
        if left > 0:
            raise Blocked(f"{what} skipped: pausing {left:.1f}s after a Polymarket rate-limit block")

    def record(self, what: str) -> Blocked:
        now = time.time()
        self.pause = min(self.pause * 2, self.MAX_S) if now - self.last < self.STREAK_WINDOW_S and self.pause else self.BASE_S
        self.last, self.until = now, now + self.pause
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        if self.stats.get("day") != day:
            self.stats["day"], self.stats["today"] = day, 0
        self.stats["total"] = int(self.stats.get("total") or 0) + 1
        self.stats["today"] = int(self.stats.get("today") or 0) + 1
        self.stats["last_ts"] = int(now)
        if self.path:
            try:
                tmp = self.path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.stats, f)
                os.replace(tmp, self.path)
            except OSError as e:
                log.warning("could not write %s: %s", self.path, e)
        return Blocked(f"{what} blocked by Polymarket rate limit (block #{self.stats['total']}, "
                       f"{self.stats['today']} today); pausing API calls {self.pause:.0f}s")


@dataclass
class OrderStatus:
    state: str
    filled: int
    avg_price: float  # price of the side bought
    maker_bps: str | None = None


class PolymarketUS:
    def __init__(self, cfg: Config, authenticated: bool):
        from polymarket_us import PolymarketUS as Client  # lazy import keeps tests offline

        kwargs = {}
        if authenticated:
            kwargs = dict(key_id=os.environ["POLYMARKET_KEY_ID"],
                          secret_key=os.environ["POLYMARKET_SECRET_KEY"])
        self.client = Client(**kwargs)
        self.cfg = cfg
        self._slugs: dict[int, str | None] = {}
        log_dir = getattr(cfg, "log_dir", None)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        self.guard = BlockGuard(os.path.join(log_dir, "blocks.json") if log_dir else None)

    def _call(self, what: str, fn, *args, critical: bool = False):
        """Run one API call. Non-critical calls are skipped while pausing after a block;
        cancels (critical) are always attempted so a resting order is never left behind."""
        if not critical:
            self.guard.check(what)
        try:
            return fn(*args)
        except Exception as e:  # noqa: BLE001
            if _is_block(e):
                raise self.guard.record(what) from None
            raise

    # ---------- discovery ----------
    def find_market(self, w: Window) -> str | None:
        if w.start in self._slugs:
            return self._slugs[w.start]
        if self.cfg.market_slug_override:
            start = dt.datetime.fromtimestamp(w.start, dt.timezone.utc)
            slug = self.cfg.market_slug_override.format(start=w.start, end=w.end, start_dt=start)
        else:
            slug = self._discover(w)
        if slug or len(self._slugs) > 50:
            self._slugs = {k: v for k, v in self._slugs.items() if k >= w.start - 7200}
        self._slugs[w.start] = slug
        return slug

    def _discover(self, w: Window) -> str | None:
        try:
            resp = self._call("discovery", self.client.events.list, {
                "active": True, "limit": 100,
                "endDateMin": _iso(w.end - 60), "endDateMax": _iso(w.end + 60),
            })
        except Exception as e:  # noqa: BLE001
            log.warning("event discovery failed: %s", e)
            return None
        for m in iter_btc_updown_markets(resp.get("events", [])):
            st, en = _parse_ts(m.get("startTime")), _parse_ts(m.get("endTime"))
            if en is not None and abs(en - w.end) > 5:
                continue
            if st is not None and abs(st - w.start) > 5:
                continue
            return m["slug"]
        return None

    def list_btc_markets(self, limit: int = 50) -> list[dict[str, Any]]:
        resp = self.client.search.query({"query": self.cfg.market_search_query,
                                         "limit": limit, "status": "active"})
        return list(iter_btc_updown_markets(resp.get("events", []), loose=True))

    def market_rules(self, slug: str) -> dict[str, float | None]:
        """minimumTradeQty and orderPriceMinTickSize for a market (None if not reported)."""
        resp = self._call("market rules", self.client.markets.retrieve_by_slug, slug)
        m = resp.get("market", resp) if isinstance(resp, dict) else {}

        def num(k: str) -> float | None:
            v = m.get(k)
            try:
                return float(v) if v is not None else None
            except (TypeError, ValueError):
                return None
        return {"min_qty": num("minimumTradeQty"), "tick": num("orderPriceMinTickSize")}

    # ---------- market data ----------
    def book(self, slug: str) -> Book | None:
        data = self._call("book", self.client.markets.book, slug)["marketData"]
        if data.get("state") not in (None, "MARKET_STATE_OPEN"):
            return None
        bids, offers = data.get("bids") or [], data.get("offers") or []
        if not bids or not offers:
            return None
        return Book(max(_px(b) for b in bids), min(_px(o) for o in offers))

    def settlement(self, slug: str) -> float | None:
        try:
            return float(self._call("settlement", self.client.markets.settlement, slug)["settlement"])
        except Exception:  # noqa: BLE001 - not settled yet
            return None

    # ---------- orders ----------
    def _api_price(self, side: str, price: float) -> float:
        if side == "down" and self.cfg.short_price_convention == "long_side":
            return 1.0 - price
        return price

    def maker_params(self, slug: str, side: str, price: float, shares: int) -> dict[str, Any]:
        return {
            "marketSlug": slug,
            "intent": "ORDER_INTENT_BUY_LONG" if side == "up" else "ORDER_INTENT_BUY_SHORT",
            "type": "ORDER_TYPE_LIMIT",
            "price": {"value": f"{self._api_price(side, price):.2f}", "currency": "USD"},
            "quantity": int(shares),
            "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL",
            "participateDontInitiate": True,  # post-only: rejected rather than crossing the spread
        }

    def preview(self, slug: str, side: str, price: float, shares: int) -> dict[str, Any]:
        return self.client.orders.preview({"request": self.maker_params(slug, side, price, shares)})

    def place_maker(self, slug: str, side: str, price: float, shares: int) -> str | None:
        resp = self._call("place", self.client.orders.create, self.maker_params(slug, side, price, shares))
        return resp.get("id")

    def cancel(self, order_id: str, slug: str) -> None:
        self._call("cancel", self.client.orders.cancel, order_id, {"marketSlug": slug}, critical=True)

    def status(self, order_id: str, side: str) -> OrderStatus:
        o = self._call("order status", self.client.orders.retrieve, order_id)["order"]
        filled = int(float(o.get("cumQuantity") or 0))
        px = float((o.get("avgPx") or {}).get("value") or 0)
        if px:
            px = self._api_price(side, px)
        return OrderStatus(o.get("state", ""), filled, px, o.get("makerCommissionsBasisPoints"))

    def cancel_all(self, slugs: list[str] | None = None) -> None:
        self._call("cancel all", self.client.orders.cancel_all, {"slugs": slugs} if slugs else None, critical=True)

    def close(self) -> None:
        self.client.close()


def iter_btc_updown_markets(events: list[dict[str, Any]], loose: bool = False):
    for ev in events:
        text = f"{ev.get('title', '')} {ev.get('slug', '')}".lower()
        is_btc = "bitcoin" in text or "btc" in text
        is_updown = "up or down" in text or "updown" in text or "up-or-down" in text
        if not is_btc or not (is_updown or loose):
            continue
        for m in ev.get("markets", []) or []:
            if m.get("slug"):
                m = dict(m)
                m.setdefault("eventTitle", ev.get("title"))
                yield m
