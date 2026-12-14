"""Round-trip trade ledger built from exchange fills (bridge /api/logs) + exit reasons from the bot log.

A trade = first opening fill of a leg until that leg is flat again. Fees count every fill (open and
close), so net matches the wallet. The ledger file keeps closed trades forever; the bridge only
serves the last 200 fills.
"""
from __future__ import annotations

import time
from typing import Any

from . import common as C

EPS = 1e-9


def _leg(f: dict[str, Any]) -> str:
    ps = str(f.get("position_side") or f.get("positionSide") or "").upper()
    if ps in ("SHORT", "LONG"):
        return ps
    side = str(f.get("type") or f.get("side") or "").upper()
    if f.get("is_close") is True:
        return "SHORT" if side == "BUY" else "LONG"
    return "SHORT" if side == "SELL" else "LONG"


def round_trips(fills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    rows = []
    for f in fills or []:
        t = str(f.get("ticket") or "")
        if t and t in seen:
            continue
        if t:
            seen.add(t)
        rows.append(f)
    rows.sort(key=lambda f: (int(f.get("time") or 0), str(f.get("ticket") or "")))
    open_: dict[tuple[str, str], dict[str, Any]] = {}
    trips: list[dict[str, Any]] = []
    for f in rows:
        sym = str(f.get("symbol") or "").upper()
        leg = _leg(f)
        side = str(f.get("type") or f.get("side") or "").upper()
        qty = float(f.get("volume") or f.get("qty") or 0)
        px = float(f.get("price") or 0)
        if not sym or qty <= 0 or px <= 0:
            continue
        opening = (leg == "SHORT" and side == "SELL") or (leg == "LONG" and side == "BUY")
        fee = float(f.get("commission") or 0)
        ts = int(f.get("time") or 0)
        key = (sym, leg)
        tr = open_.get(key)
        if opening:
            if tr is None:
                tr = {
                    "id": f"{sym}-{f.get('order_id') or f.get('ticket')}",
                    "symbol": sym,
                    "leg": leg,
                    "entry_ms": ts,
                    "open_qty": 0.0,
                    "qty": 0.0,
                    "entry_cost": 0.0,
                    "exit_qty": 0.0,
                    "exit_cost": 0.0,
                    "gross": 0.0,
                    "fees": 0.0,
                    "fills": 0,
                    "status": "open",
                }
                open_[key] = tr
            tr["open_qty"] += qty
            tr["qty"] += qty
            tr["entry_cost"] += qty * px
            tr["fees"] += fee
            tr["fills"] += 1
            continue
        if tr is None:
            continue  # closing fill whose opening is older than the fill window — cannot price it
        q = min(qty, tr["open_qty"])
        tr["open_qty"] -= q
        tr["exit_qty"] += q
        tr["exit_cost"] += q * px
        tr["gross"] += float(f.get("profit") or f.get("realized_pnl") or 0)
        tr["fees"] += fee
        tr["fills"] += 1
        tr["exit_ms"] = ts
        if tr["open_qty"] <= EPS * max(1.0, tr["qty"]):
            tr["status"] = "closed"
            trips.append(_finish(tr))
            open_.pop(key, None)
    for tr in open_.values():
        trips.append(_finish(tr))
    trips.sort(key=lambda t: t["entry_ms"])
    return trips


def _finish(tr: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in tr.items() if k not in ("open_qty",)}
    out["entry_px"] = tr["entry_cost"] / tr["qty"] if tr["qty"] else 0.0
    out["exit_px"] = tr["exit_cost"] / tr["exit_qty"] if tr["exit_qty"] else None
    out["net"] = round(tr["gross"] - tr["fees"], 6)
    out["gross"] = round(tr["gross"], 6)
    out["fees"] = round(tr["fees"], 6)
    if out["exit_px"]:
        sign = 1.0 if tr["leg"] == "SHORT" else -1.0
        out["ret_pct"] = round(sign * (out["entry_px"] - out["exit_px"]) / out["entry_px"] * 100.0, 4)
        out["hold_min"] = round((tr.get("exit_ms", tr["entry_ms"]) - tr["entry_ms"]) / 60000.0, 1)
    out.pop("entry_cost", None)
    out.pop("exit_cost", None)
    return out


def exit_reasons(since_epoch: float) -> list[tuple[float, str, str]]:
    """(epoch, symbol, reason) for executed bot exits."""
    out = []
    for ts, _lvl, _lg, msg in C.iter_log(since_epoch):
        if "EXIT_OUTCOME" in msg and "status=executed" in msg:
            kv = C.kv(msg)
            out.append((ts, kv.get("symbol", "").upper(), kv.get("reason", "")))
    return out


def attach_reasons(trips: list[dict[str, Any]], reasons: list[tuple[float, str, str]]) -> None:
    for t in trips:
        if t.get("status") != "closed" or t.get("reason"):
            continue
        ex = (t.get("exit_ms") or 0) / 1000.0
        best = None
        for ts, sym, why in reasons:
            if sym == t["symbol"] and abs(ts - ex) <= 180 and (best is None or abs(ts - ex) < abs(best[0] - ex)):
                best = (ts, why)
        if best:
            t["reason"] = best[1]
        elif (t.get("ret_pct") or 0) > 0:
            t["reason"] = "EXCHANGE_TP"  # resting TP order filled on Binance, no bot exit logged
        else:
            t["reason"] = "UNATTRIBUTED"


def refresh(mode: str | None = None) -> dict[str, Any]:
    """Pull fills, rebuild trips, merge into the persistent ledger. Returns the ledger dict."""
    path = C.agent_dir() / "ledger.json"
    led = C.load_json(path, {"trips": {}})
    if mode is None:
        try:
            mode = str(C.bridge_get("/api/status").get("mode") or "unknown")
        except C.BridgeError:
            mode = led.get("mode") or "unknown"
    data = C.bridge_get("/api/logs", {"limit": 200})
    fills = data.get("deals") or []
    trips = round_trips(fills)
    since = min((t["entry_ms"] for t in trips), default=int(time.time() * 1000)) / 1000.0 - 3600
    attach_reasons(trips, exit_reasons(since))
    book = led.setdefault("trips", {})
    for t in trips:
        prev = book.get(t["id"])
        if prev and prev.get("status") == "closed":
            continue  # closed trades are final
        t["mode"] = (prev or {}).get("mode") or mode
        book[t["id"]] = t
    # an open trip that vanished from the fill window and never closed stays as-is (reconciler flags it)
    led["mode"] = mode
    led["updated"] = C.now_iso()
    C.save_json(path, led)
    return led


def closed_trips(led: dict[str, Any], mode: str | None = None, since_ms: int = 0) -> list[dict[str, Any]]:
    rows = [
        t
        for t in (led.get("trips") or {}).values()
        if t.get("status") == "closed"
        and (mode is None or t.get("mode") == mode)
        and int(t.get("exit_ms") or 0) >= since_ms
    ]
    rows.sort(key=lambda t: int(t.get("exit_ms") or 0))
    return rows
