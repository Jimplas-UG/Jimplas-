"""Risk guardian — hard limits, checked every minute.

On a breach it writes the halt file the scanner obeys: no NEW entries, exits keep running, nothing
is closed by the guardian. It never resumes on its own; the operator runs

    desk-agents.sh resume            (re-check limits, clear halt)
    desk-agents.sh resume --reset-peak --ack-day --reset-streak

Limits (env, /etc/bilshenz.env):
    RISK_DAILY_LOSS_USD      60   UTC-day realized net (after fees) + floating
    RISK_MAX_DRAWDOWN_USD    150  equity below its high-water mark
    RISK_MAX_CONSEC_LOSSES   6    losing trades in a row (0 disables)
    RISK_STOP_RESERVE_USD    0    option A: stop NEW entries for the rest of the UTC day once the room
                                  left under the daily limit is smaller than one stop (~$21). Clears
                                  itself at the next UTC day; the hard DAILY_LOSS halt does not.
    RISK_SYMBOL_REPEAT_BLOCK 0    1 = block a coin for 24h after 2 stops inside 6h
                                  (off by default: tick replay Jul–Sep did not support it)
"""
from __future__ import annotations

import argparse
import sys
import time
from typing import Any

from . import common as C
from . import ledger as L

AGENT = "risk_guardian"


def limits() -> dict[str, float]:
    return {
        "daily_loss_usd": C.env_float("RISK_DAILY_LOSS_USD", 60.0),
        "max_drawdown_usd": C.env_float("RISK_MAX_DRAWDOWN_USD", 150.0),
        "max_consec_losses": C.env_float("RISK_MAX_CONSEC_LOSSES", 6),
        "symbol_repeat_block": C.env_float("RISK_SYMBOL_REPEAT_BLOCK", 0),
        "stop_reserve_usd": C.env_float("RISK_STOP_RESERVE_USD", 0),
    }


def _state_path():
    return C.agent_dir() / "risk-state.json"


def read_guard() -> dict[str, Any]:
    return C.load_json(C.guard_path(), {})


def write_guard(g: dict[str, Any]) -> None:
    C.save_json(C.guard_path(), g)


def halt(reason: str, rule: str, *, by: str = AGENT, data: dict[str, Any] | None = None) -> bool:
    g = read_guard()
    if g.get("halted"):
        return False
    g.update({"halted": True, "reason": reason, "rule": rule, "since": C.now_iso(), "by": by})
    if data:
        g["data"] = data
    write_guard(g)
    C.alert(AGENT, "critical", f"HALT_{rule}", f"NEW ENTRIES HALTED — {reason}. Exits still run. "
            "Resume only by operator: desk-agents.sh resume", data=data, dedupe_s=0)
    return True


def day_net(cal: dict[str, Any], day: str) -> float | None:
    for row in cal.get("days") or []:
        if row.get("date") == day:
            return float(row.get("pnl") or 0)
    return 0.0 if cal.get("ok") else None


def consec_losses(trips: list[dict[str, Any]]) -> int:
    n = 0
    for t in reversed(trips):
        if float(t.get("net") or 0) < 0:
            n += 1
        else:
            break
    return n


def evaluate(snapshot: dict[str, Any], st: dict[str, Any], lim: dict[str, float]) -> list[tuple[str, str, dict]]:
    """Pure rule check → [(rule, reason, data)] breaches. snapshot: equity, day_net, floating, trips, day."""
    out = []
    eq = snapshot["equity"]
    peak = max(float(st.get("peak_equity") or eq), eq)
    st["peak_equity"] = peak
    dd = peak - eq
    day = snapshot["day"]
    day_total = (snapshot["day_net"] or 0.0) + snapshot["floating"]
    if lim["daily_loss_usd"] > 0 and st.get("ack_day") != day and day_total <= -lim["daily_loss_usd"]:
        out.append(("DAILY_LOSS", f"day P&L {day_total:+.2f} ≤ -{lim['daily_loss_usd']:.0f}",
                    {"day_total": round(day_total, 2), "day": day}))
    elif (lim["daily_loss_usd"] > 0 and lim.get("stop_reserve_usd", 0) > 0 and st.get("ack_day") != day
          and day_total <= -(lim["daily_loss_usd"] - lim["stop_reserve_usd"])):
        room = lim["daily_loss_usd"] + day_total
        out.append(("DAILY_ROOM", f"day P&L {day_total:+.2f}: ${room:.2f} left under the "
                    f"${lim['daily_loss_usd']:.0f} limit, less than one stop (${lim['stop_reserve_usd']:.0f})",
                    {"day_total": round(day_total, 2), "day": day}))
    if lim["max_drawdown_usd"] > 0 and dd >= lim["max_drawdown_usd"]:
        out.append(("DRAWDOWN", f"drawdown {dd:.2f} from peak {peak:.2f} ≥ {lim['max_drawdown_usd']:.0f}",
                    {"drawdown": round(dd, 2), "peak": round(peak, 2), "equity": round(eq, 2)}))
    streak_from = int(st.get("streak_reset_ms") or 0)
    trips = [t for t in snapshot["trips"] if int(t.get("exit_ms") or 0) > streak_from]
    streak = consec_losses(trips)
    if lim["max_consec_losses"] > 0 and streak >= lim["max_consec_losses"]:
        out.append(("LOSS_STREAK", f"{streak} losing trades in a row", {"streak": streak}))
    snapshot["drawdown"] = round(dd, 2)
    snapshot["day_total"] = round(day_total, 2)
    snapshot["streak"] = streak
    return out


def symbol_blocks(trips: list[dict[str, Any]], now_ms: int) -> dict[str, dict[str, Any]]:
    """2 stop-outs on one coin within 6h → block it for 24h from the second stop."""
    out: dict[str, dict[str, Any]] = {}
    stops: dict[str, list[int]] = {}
    for t in trips:
        if "INVALIDATION" in str(t.get("reason") or "") or float(t.get("net") or 0) < 0:
            stops.setdefault(t["symbol"], []).append(int(t.get("exit_ms") or 0))
    for sym, ts in stops.items():
        ts.sort()
        for a, b in zip(ts, ts[1:]):
            if b - a <= 6 * 3600_000 and b + 24 * 3600_000 > now_ms:
                out[sym] = {"until_ms": b + 24 * 3600_000, "reason": "2 stops within 6h"}
    return out


def run() -> int:
    lim = limits()
    st = C.load_json(_state_path(), {})
    try:
        status = C.bridge_get("/api/status")
        cal = C.bridge_get("/api/trade-calendar")
    except C.BridgeError as e:
        st["bridge_fail"] = int(st.get("bridge_fail") or 0) + 1
        C.save_json(_state_path(), st)
        if st["bridge_fail"] >= 3:
            C.alert(AGENT, "critical", "BRIDGE_DOWN", f"bridge unreachable {st['bridge_fail']} checks in a row: {e}",
                    dedupe_s=900)
        # One slow reply is normal under load; the alert above fires on 3 in a row.
        C.log.warning("risk_guardian: bridge miss %s: %s", st["bridge_fail"], e)
        return 0 if st["bridge_fail"] < 3 else 1
    if st.pop("bridge_fail", None):
        C.clear_alert(AGENT, "BRIDGE_DOWN")
    acct = status.get("account") or {}
    mode = str(status.get("mode") or "unknown")
    if st.get("mode") != mode:
        # testnet ↔ mainnet: a new book, a new high-water mark
        st = {"mode": mode}
    bal = acct.get("balance")
    if bal is None:
        C.save_json(_state_path(), st)
        return 0
    floating = float(acct.get("profit") or 0)
    if floating:
        # Right after a stop the account can still report the closed trade's loss as floating
        # while the calendar already holds it as realized: counting both halted entries on
        # Dec 17 at -39.14 when the real day was -21.32. Floating only counts with a live book.
        try:
            pos = C.bridge_get("/api/positions")
            if isinstance(pos, dict) and pos.get("ok") and not pos.get("stale") and not pos.get("positions"):
                floating = 0.0
        except C.BridgeError:
            pass
    eq = float(bal) + floating
    led = C.load_json(C.agent_dir() / "ledger.json", {"trips": {}})
    trips = L.closed_trips(led, mode)
    day = C.utc_day()
    snap = {"equity": eq, "floating": floating, "day_net": day_net(cal, day), "trips": trips, "day": day}
    breaches = evaluate(snap, st, lim)
    g = read_guard()
    if g.get("halted") and g.get("rule") == "DAILY_ROOM" and (g.get("data") or {}).get("day") != day:
        # Option A only covers the day it fired on; a new UTC day starts with full room.
        g.update({"halted": False, "cleared": C.now_iso(), "cleared_by": "new UTC day"})
        write_guard(g)
        C.alert(AGENT, "info", "DAILY_ROOM_CLEARED", f"new UTC day {day}: entries allowed again", dedupe_s=0)
        g = read_guard()
    if breaches and not g.get("halted"):
        rule, reason, data = breaches[0]
        halt(reason, rule, data=data)
    if lim["symbol_repeat_block"] > 0:
        blocks = symbol_blocks(trips, int(time.time() * 1000))
        g = read_guard()
        if blocks != (g.get("symbol_blocks") or {}):
            new = set(blocks) - set(g.get("symbol_blocks") or {})
            g["symbol_blocks"] = blocks
            write_guard(g)
            for s in new:
                C.alert(AGENT, "warn", f"SYMBOL_BLOCK_{s}", f"{s} blocked 24h after 2 stops within 6h", dedupe_s=0)
    C.save_json(_state_path(), st)
    g = read_guard()
    report = {
        "status": "HALTED" if g.get("halted") else "OK",
        "mode": mode,
        "equity": round(eq, 2),
        "peak_equity": round(float(st.get("peak_equity") or eq), 2),
        "drawdown": snap["drawdown"],
        "day_total": snap["day_total"],
        "loss_streak": snap["streak"],
        "limits": lim,
        "halt": g if g.get("halted") else None,
        "symbol_blocks": g.get("symbol_blocks") or {},
        "headline": (
            f"HALTED: {g.get('reason')}" if g.get("halted")
            else f"OK · day {snap['day_total']:+.2f}/-{lim['daily_loss_usd']:.0f} · "
                 f"DD {snap['drawdown']:.2f}/{lim['max_drawdown_usd']:.0f} · streak {snap['streak']}/{int(lim['max_consec_losses'])}"
        ),
    }
    md = (
        f"# Risk guardian — {C.now_iso()}\n\n**{report['headline']}**\n\n"
        f"- Mode: {mode}\n- Equity: {eq:.2f} (peak {report['peak_equity']:.2f})\n"
        f"- Day P&L (net + floating): {snap['day_total']:+.2f}\n- Loss streak: {snap['streak']}\n"
    )
    C.write_report(AGENT, report, md)
    return 0


def resume(reset_peak: bool, ack_day: bool, reset_streak: bool) -> int:
    g = read_guard()
    st = C.load_json(_state_path(), {})
    if reset_peak:
        st.pop("peak_equity", None)
    if ack_day:
        st["ack_day"] = C.utc_day()
    if reset_streak:
        st["streak_reset_ms"] = int(time.time() * 1000)
    C.save_json(_state_path(), st)
    if not g.get("halted"):
        print("not halted")
        return 0
    prev = g.get("reason")
    g.update({"halted": False, "resumed_at": C.now_iso(), "last_halt": prev})
    for k in ("reason", "rule", "since", "by", "data"):
        g.pop(k, None)
    write_guard(g)
    C.alert(AGENT, "info", "RESUMED", f"operator resumed new entries (was: {prev})", dedupe_s=0)
    # Re-check right away: if the limit is still breached the guardian halts again.
    run()
    g = read_guard()
    print("HALTED AGAIN: " + str(g.get("reason")) if g.get("halted") else "resumed")
    return 0 if not g.get("halted") else 2


def main(argv: list[str] | None = None) -> int:
    C.configure_logging()
    p = argparse.ArgumentParser(prog="risk_guardian")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("status")
    h = sub.add_parser("halt")
    h.add_argument("reason")
    r = sub.add_parser("resume")
    r.add_argument("--reset-peak", action="store_true", help="new high-water mark = current equity")
    r.add_argument("--ack-day", action="store_true", help="ignore today's daily-loss limit until 00:00 UTC")
    r.add_argument("--reset-streak", action="store_true", help="count losing streak from now")
    a = p.parse_args(argv)
    if a.cmd == "run":
        return run()
    if a.cmd == "status":
        import json

        print(json.dumps({"guard": read_guard(), "state": C.load_json(_state_path(), {}), "limits": limits()}, indent=1))
        return 0
    if a.cmd == "halt":
        ok = halt(a.reason, "MANUAL", by="operator")
        print("halted" if ok else "already halted")
        return 0
    return resume(a.reset_peak, a.ack_day, a.reset_streak)


if __name__ == "__main__":
    sys.exit(main())
