"""Execution quality — hourly, over the last 24h and 7d.

  entry slippage   fill vs the signal price (bps, + = worse for us); tick backtest assumes 3 bps
  latency          signal → exchange ack (ms)
  entry failures   EXEC_FAIL by cause (connection / rejected / other)
  TP coverage      bot entries that got their exchange take-profit order
  stop overshoot   how far past the 8% stop the closing fill landed
  close retries    exits that needed a second attempt
"""
from __future__ import annotations

import sys
import time
from statistics import median
from typing import Any

from . import common as C

AGENT = "execution_quality"


def _pct(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    return s[min(len(s) - 1, int(round(q * (len(s) - 1))))]


def collect(since_epoch: float) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    fails: list[dict[str, Any]] = []
    tp_ok: list[tuple[float, str]] = []
    tp_bad: list[tuple[float, str, str]] = []
    close_retries = 0
    for ts, _lvl, _lg, msg in C.iter_log(since_epoch):
        if msg.startswith("EXEC_OK "):
            kv = C.kv(msg)
            if kv.get("manual") == "True":
                continue
            try:
                fill = float(kv.get("fill") or 0)
                ref = float(kv.get("ref") or 0) if kv.get("ref") not in (None, "None") else 0.0
                lat = float(kv.get("signal_to_ack_ms") or kv.get("latency_ms") or 0)
            except ValueError:
                continue
            side = kv.get("side", "")
            slip = None
            if fill > 0 and ref > 0:
                raw = (ref - fill) / ref if side == "SELL" else (fill - ref) / ref
                slip = round(raw * 1e4, 2)
            entries.append({"ts": ts, "symbol": kv.get("coin"), "side": side, "leg": kv.get("leg"),
                            "fill": fill, "ref": ref or None, "slip_bps": slip, "latency_ms": lat})
        elif msg.startswith("EXEC_FAIL "):
            kv = C.kv(msg)
            reason = msg.split("reason=", 1)[-1].split(" retry=")[0]
            low = reason.lower()
            cause = ("connection" if any(k in low for k in ("remote end closed", "connection", "timeout", "timed out"))
                     else "rejected" if kv.get("binance") not in (None, "None") else "other")
            fails.append({"ts": ts, "symbol": kv.get("coin"), "cause": cause, "reason": reason[:160]})
        elif msg.startswith("EXEC_TP_OK "):
            tp_ok.append((ts, C.kv(msg).get("coin", "")))
        elif msg.startswith(("EXEC_TP_SKIP ", "EXEC_TP_REJECTED ", "EXEC_TP_FAIL ")):
            code = msg.split(" ", 1)[0]
            coin = C.kv(msg).get("coin", "")
            if code == "EXEC_TP_SKIP" and "close_pending" in msg:
                continue
            tp_bad.append((ts, coin, code))
        elif "scanner close incomplete" in msg:
            close_retries += 1
    return {"entries": entries, "fails": fails, "tp_ok": tp_ok, "tp_bad": tp_bad, "close_retries": close_retries}


def stop_overshoot(trips: list[dict[str, Any]], since_ms: int, stop_pct: float) -> list[float]:
    out = []
    for t in trips:
        if int(t.get("exit_ms") or 0) < since_ms or "INVALIDATION" not in str(t.get("reason") or ""):
            continue
        adverse = -float(t.get("ret_pct") or 0)  # short: loss % = price rise %
        out.append(round(adverse - stop_pct, 3))
    return out


def summarize(raw: dict[str, Any], trips: list[dict[str, Any]], since_epoch: float, stop_pct: float) -> dict[str, Any]:
    ent = [e for e in raw["entries"] if e["leg"] in (None, "SHORT", "None")]
    slips = [e["slip_bps"] for e in ent if e["slip_bps"] is not None]
    lats = [e["latency_ms"] for e in ent if e["latency_ms"] > 0]
    # TP coverage: each entry needs an EXEC_TP_OK for the same coin within 60s
    covered = 0
    for e in ent:
        if any(c == e["symbol"] and 0 <= ts - e["ts"] <= 60 for ts, c in raw["tp_ok"]):
            covered += 1
    over = stop_overshoot(trips, int(since_epoch * 1000), stop_pct)
    causes: dict[str, int] = {}
    for f in raw["fails"]:
        causes[f["cause"]] = causes.get(f["cause"], 0) + 1
    return {
        "entries": len(ent),
        "entry_failures": len(raw["fails"]),
        "failure_causes": causes,
        "fail_rate_pct": round(100 * len(raw["fails"]) / max(1, len(ent) + len(raw["fails"])), 1),
        "slippage_bps": {"n": len(slips), "median": median(slips) if slips else None,
                         "p95": _pct(slips, 0.95), "worst": max(slips) if slips else None},
        "latency_ms": {"n": len(lats), "median": median(lats) if lats else None, "p95": _pct(lats, 0.95)},
        "tp_coverage_pct": round(100 * covered / len(ent), 1) if ent else None,
        "tp_missing": [{"coin": c, "code": code} for _ts, c, code in raw["tp_bad"]],
        "stop_overshoot_pct": {"n": len(over), "avg": round(sum(over) / len(over), 3) if over else None,
                               "worst": max(over) if over else None},
        "close_retries": raw["close_retries"],
    }


def run() -> int:
    stop_pct = C.env_float("SCANNER_INVALIDATION_PCT", 8.0)
    led = C.load_json(C.agent_dir() / "ledger.json", {"trips": {}})
    trips = [t for t in (led.get("trips") or {}).values() if t.get("status") == "closed"]
    now = time.time()
    since7 = now - 7 * 86400
    ack = C.load_json(_ack_path(), {})
    ack_ts = float(ack.get("since") or 0)
    # Graded window: last 24h, but never before an operator acknowledgement of a fixed incident.
    since24 = max(now - 86400, ack_ts)
    raw7 = collect(since7)
    raw24 = collect(since24)
    d24 = summarize(raw24, trips, since24, stop_pct)
    d7 = summarize(raw7, trips, since7, stop_pct)
    acked = None
    if ack_ts > now - 86400:
        before = summarize(collect(now - 86400), trips, now - 86400, stop_pct)
        acked = {
            "since": ack.get("at"),
            "note": ack.get("note"),
            "excluded_entries": before["entries"] - d24["entries"],
            "excluded_failures": before["entry_failures"] - d24["entry_failures"],
        }

    issues = []
    max_slip = C.env_float("EXECQ_MAX_MEDIAN_SLIP_BPS", 10.0)
    if d24["tp_coverage_pct"] is not None and d24["tp_coverage_pct"] < 100:
        issues.append(("TP_COVERAGE", "critical", f"only {d24['tp_coverage_pct']}% of entries got an exchange TP order (24h)"))
    if d24["entry_failures"]:
        issues.append(("ENTRY_FAILURES", "warn", f"{d24['entry_failures']} failed entries (24h): {d24['failure_causes']}"))
    med = d24["slippage_bps"]["median"]
    if med is not None and med > max_slip:
        issues.append(("SLIPPAGE", "warn", f"median entry slippage {med} bps > {max_slip} (backtest assumes 3)"))
    so = d24["stop_overshoot_pct"]["worst"]
    if so is not None and so > C.env_float("EXECQ_MAX_STOP_OVERSHOOT_PCT", 1.0):
        issues.append(("STOP_OVERSHOOT", "warn", f"a stop filled {so:.2f}% past the {stop_pct}% level"))
    p95 = d24["latency_ms"]["p95"]
    if p95 is not None and p95 > C.env_float("EXECQ_MAX_P95_LATENCY_MS", 1500):
        issues.append(("LATENCY", "warn", f"p95 signal→ack {p95:.0f} ms"))
    codes = {c for c, *_ in issues}
    for c in ("TP_COVERAGE", "ENTRY_FAILURES", "SLIPPAGE", "STOP_OVERSHOOT", "LATENCY"):
        if c not in codes:
            C.clear_alert(AGENT, c)
    for code, sev, msg in issues:
        C.alert(AGENT, sev, code, msg, dedupe_s=6 * 3600)

    status = "CRITICAL" if any(s == "critical" for _c, s, _m in issues) else "WARN" if issues else "OK"
    s = d24["slippage_bps"]
    window = "24h" if not acked else f"since fix-ack {str(acked['since'])[11:16]}Z"
    if not d24["entries"] and not d24["entry_failures"]:
        headline = f"{window}: no entries yet — waiting for the next trade to grade"
    else:
        headline = (
            f"{window}: {d24['entries']} entries, {d24['entry_failures']} failed, TP {d24['tp_coverage_pct']}%, "
            f"slip med {s['median']} bps, stop overshoot avg {d24['stop_overshoot_pct']['avg']}%"
        )
    report = {"status": status, "headline": headline, "last_24h": d24, "last_7d": d7, "acknowledged": acked,
              "issues": [{"code": c, "severity": sv, "message": m} for c, sv, m in issues]}

    def block(name: str, d: dict[str, Any]) -> str:
        return (
            f"## {name}\n- Entries: {d['entries']} · failed: {d['entry_failures']} {d['failure_causes'] or ''}\n"
            f"- Exchange TP placed: {d['tp_coverage_pct']}%\n"
            f"- Entry slippage bps: median {d['slippage_bps']['median']} · p95 {d['slippage_bps']['p95']} · worst {d['slippage_bps']['worst']} (n={d['slippage_bps']['n']})\n"
            f"- Signal→ack ms: median {d['latency_ms']['median']} · p95 {d['latency_ms']['p95']}\n"
            f"- Stop overshoot %: avg {d['stop_overshoot_pct']['avg']} · worst {d['stop_overshoot_pct']['worst']} (n={d['stop_overshoot_pct']['n']})\n"
            f"- Close retries: {d['close_retries']}\n"
        )

    md = f"# Execution quality — {C.now_iso()}\n\n**{status}** — {headline}\n\n" + block("Last 24h", d24) + "\n" + block("Last 7 days", d7)
    if acked:
        md += (f"\n## Acknowledged (fixed) — {acked['since']}\n- {acked['note']}\n"
               f"- Excluded from grading: {acked['excluded_entries']} entries, {acked['excluded_failures']} failures "
               f"(still counted in the 7-day block)\n")
    if issues:
        md += "\n## Issues\n" + "\n".join(f"- [{sv}] {c}: {m}" for c, sv, m in issues) + "\n"
    C.write_report(AGENT, report, md)
    return 0


def _ack_path():
    return C.agent_dir() / "execq-ack.json"


def acknowledge(note: str) -> dict[str, Any]:
    """Operator: the cause of the current issues is fixed — grade only entries from now on.
    Earlier entries stay in the 7-day numbers and are listed as acknowledged."""
    rec = {"since": time.time(), "at": C.now_iso(), "note": note}
    C.save_json(_ack_path(), rec)
    for c in ("TP_COVERAGE", "ENTRY_FAILURES", "SLIPPAGE", "STOP_OVERSHOOT", "LATENCY"):
        C.clear_alert(AGENT, c)
    C.alert(AGENT, "info", "ACK", f"operator marked execution issues fixed: {note}", dedupe_s=0)
    run()
    return rec


if __name__ == "__main__":
    C.configure_logging()
    if len(sys.argv) > 1 and sys.argv[1] == "ack":
        acknowledge(" ".join(sys.argv[2:]) or "fixed")
        print("acknowledged")
        sys.exit(0)
    sys.exit(run())
