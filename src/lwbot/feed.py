"""Live BTC-USD feed built to track CF Benchmarks' BRTI, which Polymarket US settles on.

BRTI is a licensed index calculated from several USD spot exchanges. This feed streams
public trades from BRTI-style constituent venues (Coinbase, Kraken, Bitstamp, Gemini) and
forms a composite each second: the MEDIAN of each venue's latest price, using only venues
that traded in the last `fresh_s` seconds. The median ignores a single venue's spike, much
like BRTI's own outlier handling. It is still a proxy, so near-strike outcomes can differ.

Per second the feed keeps the composite price and taker-buy / taker-sell volume from all
venues, and serves:
  * price_at(t) / twap(start, n) / brti_ref(T)  -> strike and settlement estimates
  * sigma_per_sqrt_s()   -> EWMA volatility of 10-second log returns, per sqrt(second)
  * flow_imbalance()     -> (taker buy - taker sell) / volume over the last N seconds
  * bars_df(now)         -> completed 1-minute OHLCV candles for technical analysis
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import math
import statistics
import time

import httpx
import numpy as np
import pandas as pd

log = logging.getLogger(__name__)
REST_URL = "https://api.exchange.coinbase.com/products/{pid}/candles"
KEEP_S = 4 * 3600
SAMPLE_S = 10   # volatility is measured on 10 s returns to damp bid/ask bounce
BRTI_AVG_S = 60  # Polymarket US: simple average of 60 BRTI readings in the minute before


def _iso_ts(s: str) -> float:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


# ---------------- venue adapters: (url, subscribe message, parser) ----------------
# Each parser returns a list of (unix_time, price, size, taker_buy) tuples.

def _parse_coinbase(msg: dict) -> list[tuple[float, float, float, bool]]:
    if msg.get("type") not in ("match", "last_match"):
        return []
    # Coinbase reports the MAKER's side: side == "sell" means a taker bought.
    return [(_iso_ts(msg["time"]), float(msg["price"]), float(msg["size"]), msg.get("side") == "sell")]


def _parse_kraken(msg: dict) -> list[tuple[float, float, float, bool]]:
    if msg.get("channel") != "trade" or msg.get("type") not in ("update", "snapshot"):
        return []
    # Kraken v2 `side` is the taker's side
    return [(_iso_ts(d["timestamp"]), float(d["price"]), float(d["qty"]), d.get("side") == "buy")
            for d in msg.get("data", [])]


def _parse_bitstamp(msg: dict) -> list[tuple[float, float, float, bool]]:
    if msg.get("event") != "trade":
        return []
    d = msg["data"]  # type 0 = buy (taker bought), 1 = sell
    return [(int(d["microtimestamp"]) / 1e6, float(d["price"]), float(d["amount"]), int(d["type"]) == 0)]


def _parse_gemini(msg: dict) -> list[tuple[float, float, float, bool]]:
    if msg.get("type") != "trade":
        return []
    return [(int(msg["timestamp"]) / 1000, float(msg["price"]), float(msg["quantity"]),
             msg.get("side") == "buy")]  # Gemini v2 `side` is the taker's side


VENUES = {
    "coinbase": ("wss://ws-feed.exchange.coinbase.com",
                 {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["matches", "heartbeat"]},
                 _parse_coinbase),
    "kraken": ("wss://ws.kraken.com/v2",
               {"method": "subscribe", "params": {"channel": "trade", "symbol": ["BTC/USD"]}},
               _parse_kraken),
    "bitstamp": ("wss://ws.bitstamp.net",
                 {"event": "bts:subscribe", "data": {"channel": "live_trades_btcusd"}},
                 _parse_bitstamp),
    "gemini": ("wss://api.gemini.com/v2/marketdata",
               {"type": "subscribe", "subscriptions": [{"name": "l2", "symbols": ["BTCUSD"]}]},
               _parse_gemini),
}


class PriceFeed:
    def __init__(self, venues: list[str] | None = None, fresh_s: float = 10.0):
        self.venues = venues or ["coinbase"]
        for v in self.venues:
            if v not in VENUES:
                raise ValueError(f"unknown venue {v}; choose from {list(VENUES)}")
        self.fresh_s = fresh_s
        self.last: dict[str, tuple[float, float]] = {}  # venue -> (trade time, price)
        self.px: dict[int, float] = {}        # second -> composite price
        self.buy: dict[int, float] = {}       # second -> taker-buy BTC (all venues)
        self.sell: dict[int, float] = {}      # second -> taker-sell BTC (all venues)
        self.bars: dict[int, list[float]] = {}  # minute start -> [open, high, low, close, volume]
        self.last_price: float | None = None
        self.last_recv: float = 0.0
        self.seed_sigma: float | None = None  # from 1m candles until enough live data

    # ---------- bootstrap ----------
    async def bootstrap(self, minutes: int = 300) -> None:
        """Seed volatility and candles from recent Coinbase 1-minute candles (REST, no key)."""
        end = int(time.time()) // 60 * 60
        start = end - minutes * 60
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(REST_URL.format(pid="BTC-USD"), params={
                "granularity": 60,
                "start": dt.datetime.fromtimestamp(start, dt.timezone.utc).isoformat(),
                "end": dt.datetime.fromtimestamp(end, dt.timezone.utc).isoformat(),
            })
            r.raise_for_status()
            rows = sorted(r.json())
        for ts, lo, hi, op, cl, vol in rows:
            if ts < end:
                self.bars[int(ts)] = [op, hi, lo, cl, vol]
        closes = np.array([row[4] for row in rows], dtype=float)
        if len(closes) > 30:
            rets = np.diff(np.log(closes))
            self.seed_sigma = float(np.std(rets) / math.sqrt(60))
            log.info("seed sigma from %d 1m candles: %.2e per sqrt(s)", len(closes), self.seed_sigma)

    # ---------- streaming ----------
    async def run(self) -> None:
        await asyncio.gather(*(self._run_venue(v) for v in self.venues))

    async def _run_venue(self, venue: str) -> None:
        import websockets

        url, sub, parse = VENUES[venue]
        while True:
            try:
                async with websockets.connect(url, ping_interval=20, max_size=2**22) as ws:
                    await ws.send(json.dumps(sub))
                    log.info("feed connected: %s", venue)
                    async for raw in ws:
                        try:
                            msg = json.loads(raw)
                        except ValueError:
                            continue
                        if not isinstance(msg, dict):
                            continue
                        try:
                            trades = parse(msg)
                        except (KeyError, TypeError, ValueError):
                            continue
                        for t, px, sz, tb in trades:
                            self.on_trade(t, px, sz, tb, venue=venue)
            except Exception as e:  # noqa: BLE001
                log.warning("%s feed disconnected (%s); reconnecting", venue, e)
                await asyncio.sleep(2)

    def composite(self, t: float) -> float | None:
        fresh = [p for (ts, p) in self.last.values() if t - ts <= self.fresh_s]
        return statistics.median(fresh) if fresh else None

    def on_trade(self, t: float, price: float, size: float, taker_buy: bool,
                 recv_time: float | None = None, venue: str = "coinbase") -> None:
        s = int(t)
        prev = self.last.get(venue)
        if prev is None or t >= prev[0]:
            self.last[venue] = (t, price)
        comp = self.composite(t)
        if comp is None:
            return
        self.last_price = comp
        self.last_recv = time.time() if recv_time is None else recv_time
        self.px[s] = comp
        book = self.buy if taker_buy else self.sell
        book[s] = book.get(s, 0.0) + size
        m = s // 60 * 60
        bar = self.bars.get(m)
        if bar is None:
            self.bars[m] = [comp, comp, comp, comp, size]
        else:
            bar[1], bar[2], bar[3] = max(bar[1], comp), min(bar[2], comp), comp
            bar[4] += size
        if len(self.px) > KEEP_S + 600:
            cutoff = s - KEEP_S
            for d in (self.px, self.buy, self.sell):
                for k in [k for k in d if k < cutoff]:
                    del d[k]
            for k in [k for k in self.bars if k < cutoff - 6 * 3600]:
                del self.bars[k]

    # ---------- accessors ----------
    def age(self, now: float | None = None) -> float:
        now = time.time() if now is None else now
        return now - self.last_recv if self.last_recv else float("inf")

    def price_at(self, t: float) -> float | None:
        """Composite price at or before second t (searches back 30 s)."""
        s = int(t)
        for k in range(s, s - 31, -1):
            if k in self.px:
                return self.px[k]
        return None

    def twap(self, start: int, seconds: int = 60) -> float | None:
        """Average of per-second prices over [start, start+seconds), forward-filled."""
        vals, last = [], self.price_at(start - 1)
        for s in range(start, start + seconds):
            last = self.px.get(s, last)
            if last is not None:
                vals.append(last)
        return sum(vals) / len(vals) if len(vals) >= seconds // 2 else None

    def brti_ref(self, t: int, seconds: int = BRTI_AVG_S) -> float | None:
        """Polymarket US reference value for time t: average of the `seconds` readings before t."""
        return self.twap(int(t) - seconds, seconds)

    def sigma_per_sqrt_s(self, now: float, halflife_s: float) -> float | None:
        """EWMA std of 10 s log returns, scaled to per sqrt(second)."""
        end = int(now)
        start = end - int(6 * halflife_s)
        grid, last = [], self.price_at(start)
        for s in range(start, end + 1, SAMPLE_S):
            for k in range(s - SAMPLE_S + 1, s + 1):
                last = self.px.get(k, last)
            grid.append(last)
        arr = np.array([g for g in grid if g is not None], dtype=float)
        if len(arr) < 60:  # under ~10 minutes of live data: fall back to the candle seed
            return self.seed_sigma
        r = np.diff(np.log(arr))
        lam = 0.5 ** (SAMPLE_S / halflife_s)
        w = lam ** np.arange(len(r))[::-1]
        var10 = float(np.sum(w * r * r) / np.sum(w))
        live = math.sqrt(var10 / SAMPLE_S)
        return live if self.seed_sigma is None or len(arr) > 180 else max(live, self.seed_sigma)

    def bars_df(self, now: float) -> pd.DataFrame:
        """Completed 1-minute bars (the bar in progress is excluded)."""
        cur = int(now) // 60 * 60
        keys = sorted(k for k in self.bars if k < cur)
        return pd.DataFrame([self.bars[k] for k in keys], index=keys,
                            columns=["open", "high", "low", "close", "volume"])

    def flow_imbalance(self, now: float, lookback_s: float) -> tuple[float, float]:
        """(imbalance in [-1, 1], total BTC volume) over the last `lookback_s` seconds."""
        end = int(now)
        b = sum(self.buy.get(s, 0.0) for s in range(end - int(lookback_s) + 1, end + 1))
        a = sum(self.sell.get(s, 0.0) for s in range(end - int(lookback_s) + 1, end + 1))
        vol = a + b
        return ((b - a) / vol if vol > 0 else 0.0), vol


CoinbaseFeed = PriceFeed  # backwards-compatible name (single venue by default)
