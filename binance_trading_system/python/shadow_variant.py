"""Paper-only side-by-side test of CAND_A rule variants. Never sends an order.

Every live entry signal (a coin turning PENDING) is offered to each paper book. A book takes it
when its slot is free, the coin's 24h % is inside its band, and the coin is not blocked by its own
24h stop block. Exits use the same 10% TP / 8% SL on scanner prices. Both books see the identical
signal stream, so "cap35" vs "cap40" (the live band) is a fair comparison.

State: SHADOW_STATE_PATH (default /var/lib/bilshenz/shadow-variants.json). Log tag: SHADOW.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
import time
from typing import Any

log = logging.getLogger("shadow_variant")

NOTIONAL = 250.0
COST_FRAC = 2 * 0.0005 + 0.0003  # taker fee in and out + slippage, same as the tick replay
TP_PCT = 10.0
SL_PCT = 8.0
STOP_BLOCK_MS = 24 * 3600 * 1000

BOOKS: dict[str, dict[str, float]] = {
    "cap40": {"min_24h": 22.0, "max_24h": 40.0},  # live CAND_A band
    "cap35": {"min_24h": 22.0, "max_24h": 35.0},  # candidate
}


def _default_path() -> str:
    explicit = os.environ.get("SHADOW_STATE_PATH")
    if explicit:
        return explicit
    base = os.path.basename(sys.argv[0] if sys.argv else "")
    if base.startswith("test_"):
        return os.path.join(tempfile.gettempdir(), f"bilshenz-test-shadow-{os.getpid()}.json")
    return "/var/lib/bilshenz/shadow-variants.json"


class ShadowBooks:
    def __init__(self, path: str | None = None) -> None:
        self.path = path or _default_path()
        self._lock = threading.Lock()
        self.state: dict[str, Any] = {"started_ms": int(time.time() * 1000), "books": {}}
        try:
            with open(self.path, encoding="utf-8") as f:
                self.state = json.load(f)
        except (OSError, ValueError):
            pass
        for name in BOOKS:
            self.state["books"].setdefault(name, {"open": None, "closed": [], "blocks": {}})

    def _save(self) -> None:
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("shadow save: %s", e)

    def on_signal(self, symbol: str, price: float, pct_24h: float, now_ms: int | None = None) -> None:
        if not (price > 0):
            return
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        changed = False
        with self._lock:
            for name, rule in BOOKS.items():
                b = self.state["books"][name]
                if b["open"] is not None:
                    continue
                if not (rule["min_24h"] <= pct_24h <= rule["max_24h"]):
                    continue
                if int(b["blocks"].get(symbol) or 0) > now:
                    continue
                b["open"] = {"symbol": symbol, "entry": price, "pct_24h": round(pct_24h, 3), "t_in": now,
                             "tp": price * (1 - TP_PCT / 100), "sl": price * (1 + SL_PCT / 100)}
                log.info("SHADOW %s open %s @ %s pct24h=%.2f", name, symbol, price, pct_24h)
                changed = True
            if changed:
                self._save()

    def on_price(self, symbol: str, price: float, now_ms: int | None = None) -> None:
        if not (price > 0):
            return
        now = int(now_ms if now_ms is not None else time.time() * 1000)
        changed = False
        with self._lock:
            for name, b in self.state["books"].items():
                o = b.get("open")
                if not o or o["symbol"] != symbol:
                    continue
                if price <= o["tp"]:
                    reason, exit_px = "TP", o["tp"]
                elif price >= o["sl"]:
                    reason, exit_px = "SL", price  # a stop fills at market, not at the level
                else:
                    continue
                pnl = NOTIONAL * (o["entry"] - exit_px) / o["entry"] - NOTIONAL * COST_FRAC
                b["closed"].append({**o, "exit": exit_px, "t_out": now, "reason": reason, "pnl": round(pnl, 2)})
                b["open"] = None
                if reason == "SL":
                    b["blocks"][symbol] = now + STOP_BLOCK_MS
                log.info("SHADOW %s close %s %s pnl=%+.2f", name, symbol, reason, pnl)
                changed = True
            if changed:
                self._save()

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {"started_ms": self.state.get("started_ms")}
        with self._lock:
            for name, b in self.state["books"].items():
                c = b["closed"]
                wins = sum(1 for t in c if t["pnl"] > 0)
                out[name] = {
                    "trades": len(c),
                    "wins": wins,
                    "net": round(sum(t["pnl"] for t in c), 2),
                    "open": (b["open"] or {}).get("symbol"),
                }
        return out
