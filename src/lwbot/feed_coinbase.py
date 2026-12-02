"""Live BTC-USD trade feed from Coinbase Exchange (reachable from the US).

Keeps, per second: the last trade price and taker-buy / taker-sell volume.
From that it serves:
  * price_at(t) / twap(start, n)  -> strike and settlement estimates
  * sigma_per_sqrt_s()            -> EWMA volatility of 10-second log returns, per sqrt(second)
  * flow_imbalance(lookback)      -> (taker buy - taker sell) / volume over the last N seconds
  * bars_df(now)                  -> completed 1-minute OHLCV candles for technical analysis
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import math
import time

import httpx
import numpy as np
import pandas as pd

log = logging.getLogger(__name__)
WS_URL = "wss://ws-feed.exchange.coinbase.com"
REST_URL = "https://api.exchange.coinbase.com/products/{pid}/candles"
KEEP_S = 4 * 3600
SAMPLE_S = 10  # volatility is measured on 10 s returns to damp bid/ask bounce


class CoinbaseFeed:
    def __init__(self, product: str = "BTC-USD"):
        self.product = product
        self.px: dict[int, float] = {}        # second -> last trade price
        self.buy: dict[int, float] = {}       # second -> taker-buy BTC
        self.sell: dict[int, float] = {}      # second -> taker-sell BTC
        self.last_price: float | None = None
        self.last_recv: float = 0.0
        self.seed_sigma: float | None = None  # from 1m candles until enough live data
        self.bars: dict[int, list[float]] = {}  # minute start -> [open, high, low, close, volume]

    # ---------- bootstrap ----------
    async def bootstrap(self, minutes: int = 300) -> None:
        """Seed volatility from recent 1-minute candles (REST, no key)."""
        end = int(time.time()) // 60 * 60
        start = end - minutes * 60
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(REST_URL.format(pid=self.product), params={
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
        import websockets

        sub = {"type": "subscribe", "product_ids": [self.product], "channels": ["matches", "heartbeat"]}
        while True:
            try:
                async with websockets.connect(WS_URL, ping_interval=20, max_size=2**22) as ws:
                    await ws.send(json.dumps(sub))
                    async for raw in ws:
                        msg = json.loads(raw)
                        if msg.get("type") in ("match", "last_match"):
                            t = dt.datetime.fromisoformat(msg["time"].replace("Z", "+00:00")).timestamp()
                            # Coinbase reports the MAKER's side: side == "sell" means a taker bought.
                            self.on_trade(t, float(msg["price"]), float(msg["size"]),
                                          taker_buy=msg.get("side") == "sell")
            except Exception as e:  # noqa: BLE001
                log.warning("feed disconnected (%s); reconnecting", e)
                await asyncio.sleep(2)

    def on_trade(self, t: float, price: float, size: float, taker_buy: bool,
                 recv_time: float | None = None) -> None:
        s = int(t)
        self.last_price = price
        self.last_recv = time.time() if recv_time is None else recv_time
        self.px[s] = price
        book = self.buy if taker_buy else self.sell
        book[s] = book.get(s, 0.0) + size
        m = s // 60 * 60
        bar = self.bars.get(m)
        if bar is None:
            self.bars[m] = [price, price, price, price, size]
        else:
            bar[1], bar[2], bar[3] = max(bar[1], price), min(bar[2], price), price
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
        """Last trade price at or before second t (searches back 30 s)."""
        s = int(t)
        for k in range(s, s - 31, -1):
            if k in self.px:
                return self.px[k]
        return None

    def twap(self, start: int, seconds: int = 60) -> float | None:
        vals, last = [], self.price_at(start - 1)
        for s in range(start, start + seconds):
            last = self.px.get(s, last)
            if last is not None:
                vals.append(last)
        return sum(vals) / len(vals) if len(vals) >= seconds // 2 else None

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
