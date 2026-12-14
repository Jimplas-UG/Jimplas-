"""Reconciler — the bot's view vs the exchange, every 5 minutes.

Checks (each ok / warn / critical, time-based ones only after a grace period):
  BRIDGE        bridge reachable, exchange session connected, private stream up
  SCANNER_FEED  scanner receiving ticks
  TP_ORDER      every open leg has a resting take-profit order on Binance
  BOOK_MATCH    the scanner's active symbol == the exchange's open positions
  HISTORY       today's fills (net of fees) == the calendar's day
  BALANCE       wallet == baseline + every Binance income row since (realized, fees, funding, transfers)
  EXEC_GATE     SCANNER_EXEC=1 but entries blocked for an unexplained reason
Also refreshes the trade ledger used by the guardian and the auditor.
"""
from __future__ import annotations

import os
import sys
import time
from typing import Any

from . import common as C
from . import ledger as L

AGENT = "reconciler"
TP_TYPES = {"TAKE_PROFIT_MARKET", "TAKE_PROFIT"}


def _grace(st: dict[str, Any], key: str, bad: bool, grace_s: float) -> bool:
    """True when `bad` has held for grace_s. Tracks first-seen in st['since']."""
    since = st.setdefault("since", {})
    if not bad:
        since.pop(key, None)
        return False
    first = since.setdefault(key, time.time())
    return time.time() - first >= grace_s


def check_tp(positions: list[dict[str, Any]], orders_by_sym: dict[str, list[dict[str, Any]]]) -> list[str]:
    """Symbols whose open leg has no take-profit order on the reducing side."""
    missing = []
    for p in positions:
        sym = str(p.get("symbol") or "").upper()
        leg = str(p.get("positionSide") or p.get("leg") or "").upper()
        want_side = "BUY" if leg == "SHORT" or str(p.get("type")).upper() == "SELL" else "SELL"
        ok = any(
            str(o.get("type") or "").upper() in TP_TYPES
            and str(o.get("side") or "").upper() == want_side
            for o in orders_by_sym.get(sym, [])
        )
        if not ok:
            missing.append(sym)
    return missing


def history_vs_calendar(fills: list[dict[str, Any]], cal: dict[str, Any], day: str) -> tuple[float, float]:
    fills_net = 0.0
    seen = set()
    for f in fills:
        t = str(f.get("ticket") or "")
        if t in seen:
            continue
        seen.add(t)
        if C.utc_day(f.get("time")) != day:
            continue
        fills_net += float(f.get("profit") or 0) - float(f.get("commission") or 0)
    cal_net = 0.0
    for row in cal.get("days") or []:
        if row.get("date") == day:
            cal_net = float(row.get("pnl") or 0)
    return round(fills_net, 4), round(cal_net, 4)


def run() -> int:
    st = C.load_json(C.agent_dir() / "reconciler-state.json", {})
    checks: list[dict[str, Any]] = []

    def add(name: str, level: str, detail: str, alert_level: str | None = None) -> None:
        checks.append({"check": name, "level": level, "detail": detail})
        if level == "ok":
            C.clear_alert(AGENT, name)
        elif alert_level:
            C.alert(AGENT, alert_level, name, detail, dedupe_s=1800)

    try:
        status = C.bridge_get("/api/status")
        positions = C.bridge_get("/api/positions").get("positions") or []
        snap = C.bridge_get("/api/scanner/snapshot")
        cal = C.bridge_get("/api/trade-calendar")
        fills = C.bridge_get("/api/logs", {"limit": 200}).get("deals") or []
    except C.BridgeError as e:
        st["bridge_fail"] = int(st.get("bridge_fail") or 0) + 1
        lvl = "critical" if st["bridge_fail"] >= 2 else "warn"
        add("BRIDGE", lvl, f"bridge unreachable ({st['bridge_fail']} in a row): {e}",
            "critical" if lvl == "critical" else None)
        _finish(st, checks)
        return 0 if lvl == "warn" else 1
    st.pop("bridge_fail", None)

    mode = str(status.get("mode") or "unknown")
    uds = status.get("user_data_stream") or {}
    bridge_bad = not status.get("connected") or not uds.get("ws_connected")
    if _grace(st, "BRIDGE", bridge_bad, 120):
        add("BRIDGE", "critical", f"connected={status.get('connected')} private_stream={uds.get('ws_connected')}", "critical")
    else:
        add("BRIDGE", "ok", f"{mode} connected, private stream up")

    sc = snap.get("scanner") or {}
    age = sc.get("last_tick_age_s")
    feed_bad = age is None or float(age) > 60
    if _grace(st, "SCANNER_FEED", feed_bad, 120):
        add("SCANNER_FEED", "critical", f"scanner last tick {age}s ago", "critical")
    else:
        add("SCANNER_FEED", "ok", f"last tick {age}s ago")

    open_syms = sorted({str(p.get("symbol") or "").upper() for p in positions if float(p.get("volume") or 0) > 0})
    orders: dict[str, list[dict[str, Any]]] = {}
    unknown: list[str] = []
    for s in open_syms:
        try:
            r = C.bridge_get("/api/open-orders", {"symbol": s})
        except C.BridgeError:
            r = {"ok": False}
        if r.get("ok") is False:
            unknown.append(s)  # could not read (rate-limit pause) — not evidence of a missing TP
        else:
            orders[s] = r.get("orders") or []
    missing = [m for m in check_tp([p for p in positions if str(p.get("symbol") or "").upper() not in unknown], orders)]
    if unknown and not missing:
        add("TP_ORDER", "warn", f"could not read orders for {', '.join(unknown)} — will re-check")
    elif missing and _grace(st, "TP_ORDER", True, 300):
        add("TP_ORDER", "critical",
            f"no take-profit order on Binance for {', '.join(missing)} (bot's own TP still watches)", "critical")
    elif missing:
        add("TP_ORDER", "warn", f"no TP order yet for {', '.join(missing)} (grace)")
    else:
        _grace(st, "TP_ORDER", False, 0)
        add("TP_ORDER", "ok", f"{len(open_syms)} open, all with TP orders" if open_syms else "flat")

    active = str(sc.get("active_symbol") or "").upper()
    bot_syms = [active] if active else []
    mismatch = sorted(set(bot_syms) ^ set(open_syms))
    if _grace(st, "BOOK_MATCH", bool(mismatch), 180):
        add("BOOK_MATCH", "critical", f"bot active={bot_syms or 'none'} exchange={open_syms or 'flat'}", "critical")
    else:
        add("BOOK_MATCH", "ok", f"bot={bot_syms or 'none'} exchange={open_syms or 'flat'}")

    day = C.utc_day()
    if cal.get("stale"):
        add("HISTORY", "ok", "calendar stale (rate-limit pause) — skipped this run")
    else:
        f_net, c_net = history_vs_calendar(fills, cal, day)
        diff = round(f_net - c_net, 2)
        if abs(diff) > 0.05 and _grace(st, "HISTORY", True, 900):
            add("HISTORY", "warn", f"today fills net {f_net:+.2f} vs calendar {c_net:+.2f} (diff {diff:+.2f})", "warn")
        else:
            if abs(diff) <= 0.05:
                _grace(st, "HISTORY", False, 0)
            add("HISTORY", "ok", f"today {c_net:+.2f} = fills {f_net:+.2f}")

    acct = status.get("account") or {}
    bal = acct.get("balance")
    base = st.get("balance_base")
    if bal is None:
        pass
    elif acct.get("stale"):
        # The bridge says its balance is not current — that is not a mismatch, but it must not last.
        if _grace(st, "BALANCE_STALE", True, 600):
            add("BALANCE", "warn", f"bridge balance stale for 10+ min ({acct.get('warning') or 'no stream'})", "warn")
        else:
            add("BALANCE", "ok", "balance momentarily stale — re-checking")
    else:
        _grace(st, "BALANCE_STALE", False, 0)
        if not base or base.get("mode") != mode or not base.get("ts_ms"):
            st["balance_base"] = base = {"mode": mode, "balance": float(bal), "ts_ms": int(time.time() * 1000),
                                         "ts": C.now_iso()}
        try:
            inc = C.bridge_get("/api/income-summary", {"since_ms": base["ts_ms"]}, timeout=60)
        except C.BridgeError as e:
            inc = {"ok": False, "error": str(e)}
        if not inc.get("ok"):
            add("BALANCE", "ok", f"income ledger unavailable ({inc.get('error')}) — re-checking")
        else:
            expected = float(base["balance"]) + float(inc.get("total") or 0)
            diff = round(float(bal) - expected, 2)
            tol = C.env_float("RECON_BALANCE_TOL_USD", 0.05)
            parts = ", ".join(f"{k} {v:+.2f}" for k, v in sorted((inc.get("by_type") or {}).items()))
            if abs(diff) > tol and _grace(st, "BALANCE", True, 600):
                add("BALANCE", "critical",
                    f"wallet {float(bal):.2f} vs Binance ledger {expected:.2f} (diff {diff:+.2f}) since {base['ts']} [{parts}]",
                    "critical")
            elif abs(diff) > tol:
                add("BALANCE", "ok", f"wallet {float(bal):.2f} vs ledger {expected:.2f} settling ({diff:+.2f})")
            else:
                _grace(st, "BALANCE", False, 0)
                add("BALANCE", "ok", f"wallet {float(bal):.2f} = Binance ledger since {base['ts']} [{parts or 'no income'}]")

    armed = os.environ.get("SCANNER_EXEC", "0").strip() == "1"
    block = str(sc.get("exec_block") or "")
    explained = (not block) or block.startswith(("RISK_HALT", "EMERGENCY_STOP"))
    if armed and _grace(st, "EXEC_GATE", not explained, 900):
        add("EXEC_GATE", "warn", f"armed but entries blocked: {block}", "warn")
    else:
        add("EXEC_GATE", "ok", f"armed={armed} block={block or 'none'}")

    try:
        L.refresh(mode)
    except C.BridgeError as e:
        add("LEDGER", "warn", f"ledger refresh failed: {e}")
    _finish(st, checks)
    return 0


def _finish(st: dict[str, Any], checks: list[dict[str, Any]]) -> None:
    C.save_json(C.agent_dir() / "reconciler-state.json", st)
    worst = max((C.SEVERITY_ORDER.get(c["level"], 0) for c in checks), default=0)
    level = {0: "OK", 1: "WARN", 2: "CRITICAL"}[worst]
    bad = [c for c in checks if c["level"] != "ok"]
    report = {
        "status": level,
        "checks": checks,
        "headline": "all checks match" if not bad else "; ".join(f"{c['check']}: {c['detail']}" for c in bad)[:300],
    }
    md = f"# Reconciler — {C.now_iso()}\n\n**{level}**\n\n" + "\n".join(
        f"- {'✅' if c['level'] == 'ok' else '⚠️' if c['level'] == 'warn' else '🔴'} **{c['check']}** — {c['detail']}"
        for c in checks
    ) + "\n"
    C.write_report(AGENT, report, md)


if __name__ == "__main__":
    C.configure_logging()
    sys.exit(run())
