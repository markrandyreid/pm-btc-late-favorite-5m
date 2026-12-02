"""Command line: python -m lwbot <command>"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import time

from .config import Config


def load_dotenv(path: str = ".env") -> None:
    """Load KEY=VALUE lines from .env into the environment (existing variables win)."""
    import os
    from pathlib import Path

    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and v and k not in os.environ:
            os.environ[k] = v


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="lwbot", description="Late-window favorite maker bot")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="paper trade (default) or live trade")
    r.add_argument("--live", action="store_true", help="real orders (see README for all switches)")

    sub.add_parser("markets", help="list BTC Up/Down markets on Polymarket US")
    c = sub.add_parser("check", help="preview (not place) a post-only order on the current window")
    c.add_argument("--price", type=float, default=0.90)

    g = sub.add_parser("gatestudy", help="replay the distance gate on Binance 1 s history")
    g.add_argument("--start", required=True, help="YYYY-MM-DD")
    g.add_argument("--end", required=True, help="YYYY-MM-DD")
    g.add_argument("--k", default="1.5,2,2.5,3,3.5,4", help="comma-separated k_sigma values")
    g.add_argument("--ta", action="store_true",
                   help="also test the 1-minute TA filters from tune.*_grid in config.yaml")

    tu = sub.add_parser("retrain", help="re-fit k_sigma / max_bid now and write tuned.yaml")
    tu.add_argument("--days", type=int, default=None, help="override tune.lookback_days")

    rp = sub.add_parser("report", help="validation stats from logs/")
    rp.add_argument("--min-fills", type=int, default=200)

    a = ap.parse_args(argv)
    load_dotenv()
    import os
    handlers: list[logging.Handler] = [] if os.environ.get("LWBOT_NO_CONSOLE") else [logging.StreamHandler()]
    if a.cmd == "run":
        from logging.handlers import RotatingFileHandler
        from pathlib import Path
        Path("logs").mkdir(exist_ok=True)
        handlers.append(RotatingFileHandler("logs/bot.log", maxBytes=10_000_000, backupCount=5,
                                            encoding="utf-8"))
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", handlers=handlers)
    for noisy in ("httpx", "httpcore", "websockets"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    cfg = Config.load(a.config)

    if a.cmd == "run":
        import os
        from pathlib import Path
        from .bot import Bot
        Path("logs").mkdir(exist_ok=True)
        Path("logs/bot.pid").write_text(str(os.getpid()), encoding="utf-8")  # used by stop scripts
        bot = Bot(cfg, live=a.live, config_path=a.config)
        try:
            asyncio.run(bot.run())
        except KeyboardInterrupt:
            pass
    elif a.cmd == "markets":
        from .exec_polymarket_us import PolymarketUS
        pm = PolymarketUS(cfg, authenticated=False)
        for m in pm.list_btc_markets():
            print(f"{m.get('slug')}  {m.get('startTime')} -> {m.get('endTime')}  {m.get('eventTitle')}")
    elif a.cmd == "check":
        from .exec_polymarket_us import PolymarketUS
        from .windows import current_window
        pm = PolymarketUS(cfg, authenticated=True)
        w = current_window(cfg.timeframe, time.time())
        slug = pm.find_market(w)
        print("window", w.start, "slug", slug)
        if not slug:
            raise SystemExit("no market found; set market_slug_override in config.yaml")
        print("book (Up side):", pm.book(slug))
        print("market rules:", pm.market_rules(slug),
              "(min_qty = minimumTradeQty in contracts, tick = orderPriceMinTickSize)")
        for side in ("up", "down"):
            print(f"--- preview BUY {side} x{cfg.risk.shares} @ {a.price:.2f} (post-only) ---")
            print(json.dumps(pm.preview(slug, side, a.price, cfg.risk.shares), indent=2, default=str))
    elif a.cmd == "gatestudy":
        from .gatestudy import run
        ks = [float(x) for x in a.k.split(",")]
        df = run(a.start, a.end, cfg.window_len, cfg.strategy, cfg.data_dir, ks, cfg.vol_halflife_s,
                 cfg.tune.ta_against_grid if a.ta else None,
                 cfg.tune.rsi_exhaustion_grid if a.ta else None)
        import pandas as pd
        with pd.option_context("display.width", 160, "display.float_format", "{:.4f}".format):
            print(df.to_string(index=False))
        print("\nwin_rate_first = leader's win rate when the gate first opens.\n"
              "Keep max_bid comfortably below wilson_lo_first for your chosen k.")
    elif a.cmd == "retrain":
        from .tune import retrain
        if a.days:
            cfg.tune.lookback_days = a.days
        res = retrain(cfg, a.config, "manual")
        print(json.dumps(res, indent=2, default=str))
    elif a.cmd == "report":
        from .report import build
        print(build(cfg.log_dir, a.min_fills))
