"""Strategy sentinel — makes sure the bot runs exactly the approved strategy, follows it on every trade,
does not leak money in execution, and stays inside the forecast the approval was based on.

Every 5 minutes:
  CONFIG     live scanner knobs == approved knobs                          (critical on drift)
  MODE       testnet/mainnet == approved mode                              (critical: unapproved switch)
  CODE       strategy files unchanged since approval                       (critical) · plumbing files (warn)
  ENV        SCANNER_* / RISK_* settings unchanged since approval          (critical)
  RULES      every entry since approval passed the entry rules (ENTRY_CONTEXT log)  (critical)
  COOLDOWN   no re-entry on a coin inside the stop block                   (critical)
  ONE_SLOT   no overlapping trades, no LONG legs while hedges are off      (critical)
  LEAKS      stop slippage, take-profit shortfall, position size, fees     (warn / critical)
  FORECAST   losing streak, drawdown, 28-day net, mean per trade vs the approved forecast

Approve the current state (after reviewing a change):
    python -m desk_agents.strategy_sentinel approve "note"
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from . import common as C
from . import ledger as L

AGENT = "strategy_sentinel"
PY_DIR = Path(__file__).resolve().parent.parent
STRATEGY_FILES = ("momentum_scanner.py", "frozen_strategy.py", "execution_engine.py", "leverage_policy.py")
PLUMBING_FILES = ("binance_connector.py", "main.py", "user_data_stream.py", "scanner_stream.py")
KNOBS = ("scanner_variant", "min_pct_24h", "max_pct_24h", "short_tp_pct", "invalidation_pct", "retrace_entry_pct",
         "gain_threshold_pct", "min_quote_vol_24h", "invalidation_cooldown_s", "recovery_hedges_enabled",
         "partition_usd", "short_partition_pct", "one_trade_at_a_time", "max_retrace_entry_pct", "entry_timeframe")
ENV_PREFIXES = ("SCANNER_", "RISK_")
ENV_EXTRA = ("BINANCE_TESTNET", "STRATEGY_FREEZE")

# Fixed CAND_A forecast: 1s tick replay Oct 14 – Dec 13 2026 (214 trades, +$535.03, PF 1.24, win 51.9%,
# max DD $272.76, longest losing streak 8, Monte Carlo bad month p5 ≈ -$200).
DEFAULT_FORECAST = {
    "source": "cand_a 1s replay Oct 14 - Dec 13 2026",
    "mean_per_trade": 2.50, "per_trade_std": 23.25, "win_pct": 51.9, "trades_per_day": 3.6,
    "avg_win": 25.47, "avg_loss": -21.51, "max_losing_streak": 8, "max_drawdown": 272.76,
    "drawdown_limit": 300.0, "month_p5": -200.0, "notional_usd": 250.0,
}

ENTRY_RE = re.compile(
    r"ENTRY_CONTEXT coin=(\S+) variant=(\S+) pct24h=(\S+) vol24h=(\S+) qual=(\S+) retrace=(\S+) price=(\S+) tp=(\S+)")


def _sha(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return None


def code_hashes() -> dict[str, str | None]:
    return {f: _sha(PY_DIR / f) for f in STRATEGY_FILES + PLUMBING_FILES}


def env_snapshot() -> dict[str, str]:
    return {k: v for k, v in sorted(os.environ.items()) if k.startswith(ENV_PREFIXES) or k in ENV_EXTRA}


def knob_snapshot(meta: dict[str, Any]) -> dict[str, Any]:
    return {k: meta.get(k) for k in KNOBS}


def _approved_path() -> Path:
    return C.agent_dir() / "approved-strategy.json"


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool) and not isinstance(b, bool):
        return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-9)
    return a == b


def diff(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    return [f"{k}: {old.get(k)!r} → {new.get(k)!r}" for k in sorted(set(old) | set(new)) if not _same(old.get(k), new.get(k))]


def entry_contexts(since_epoch: float) -> list[dict[str, Any]]:
    out = []
    for ts, _lvl, _lg, msg in C.iter_log(since_epoch):
        m = ENTRY_RE.search(msg)
        if not m:
            continue
        sym, var, p24, vol, qual, retr, price, tp = m.groups()
        out.append({"ts": ts, "symbol": sym, "variant": var, "pct24h": float(p24), "vol24h": float(vol),
                    "qual": float(qual), "retrace": float(retr), "price": float(price), "tp": float(tp)})
    return out


def rule_breaches(ctx: dict[str, Any], knobs: dict[str, Any]) -> list[str]:
    bad = []
    if ctx["variant"] != knobs.get("scanner_variant"):
        bad.append(f"variant {ctx['variant']} ≠ {knobs.get('scanner_variant')}")
    lo, hi = float(knobs.get("min_pct_24h") or -1e9), float(knobs.get("max_pct_24h") or 1e9)
    if not (lo - 1e-6 <= ctx["pct24h"] <= hi + 1e-6):
        bad.append(f"24h {ctx['pct24h']:.2f}% outside {lo:g}–{hi:g}%")
    if ctx["vol24h"] + 1e-6 < float(knobs.get("min_quote_vol_24h") or 0):
        bad.append(f"volume ${ctx['vol24h'] / 1e6:.1f}M < ${float(knobs['min_quote_vol_24h']) / 1e6:.0f}M")
    if ctx["qual"] + 1e-6 < float(knobs.get("gain_threshold_pct") or 0):
        bad.append(f"pump {ctx['qual']:.2f}% < {knobs.get('gain_threshold_pct')}%")
    r_lo, r_hi = float(knobs.get("retrace_entry_pct") or 0), float(knobs.get("max_retrace_entry_pct") or 1e9)
    if not (r_lo - 1e-6 <= ctx["retrace"] <= r_hi + 1e-6):
        bad.append(f"pullback {ctx['retrace']:.2f}% outside {r_lo:g}–{r_hi:g}%")
    return bad


def market_data_check(meta: dict[str, Any]) -> tuple[str, str]:
    """The 24h % and volume rules are blind when the stats stop refreshing (frozen Dec 14-16)."""
    if not meta.get("scanner_variant") or "market_stats_age_s" not in meta:
        return "ok", "24h stats age not reported"
    age = meta.get("market_stats_age_s")
    if age is None:
        return "warn", "no 24h stats since the bot started — no trade can open until they load"
    if float(age) > 900:
        return "critical", f"24h stats are {float(age) / 60:.0f} min old — new entries are held"
    return "ok", f"24h stats {float(age):.0f}s old"


def trade_checks(trips: list[dict[str, Any]], open_trips: list[dict[str, Any]], knobs: dict[str, Any],
                 fc: dict[str, Any]) -> list[tuple[str, str, str]]:
    """[(code, level, detail)] for cooldown, one-slot, leg and leak rules."""
    out: list[tuple[str, str, str]] = []
    allt = sorted(trips + open_trips, key=lambda t: int(t.get("entry_ms") or 0))
    block_ms = int(knobs.get("invalidation_cooldown_s") or 0) * 1000
    inv = float(knobs.get("invalidation_pct") or 8.0)
    tp = float(knobs.get("short_tp_pct") or 10.0)
    last_stop: dict[str, int] = {}
    prev_exit = 0
    prev_id = ""
    for t in allt:
        sym, e_ms, x_ms = t.get("symbol"), int(t.get("entry_ms") or 0), int(t.get("exit_ms") or 0)
        tid = t.get("id") or f"{sym}@{e_ms}"
        if str(t.get("leg") or "").upper() != "SHORT" and not knobs.get("recovery_hedges_enabled"):
            out.append(("LONG_LEG", "critical", f"{tid}: {t.get('leg')} trade while recovery longs are off"))
        if sym in last_stop and block_ms and e_ms - last_stop[sym] < block_ms:
            out.append(("COOLDOWN", "critical",
                        f"{tid}: re-entered {(e_ms - last_stop[sym]) / 3600_000:.1f}h after a stop (block {block_ms / 3600_000:g}h)"))
        if knobs.get("one_trade_at_a_time") and prev_exit and e_ms < prev_exit:
            out.append(("ONE_SLOT", "critical", f"{tid} opened while {prev_id} was still open"))
        if t.get("status") == "closed":
            reason = str(t.get("reason") or "")
            ret = float(t.get("ret_pct") or 0)
            if "INVALIDATION" in reason:
                last_stop[sym] = x_ms
                if ret < -(inv + 1.0):
                    out.append(("STOP_SLIPPAGE", "warn", f"{tid}: stop filled at {ret:.2f}% (rule −{inv:g}%)"))
            if reason == "SHORT_TP" and ret < tp - 1.0:
                out.append(("TP_SHORTFALL", "warn", f"{tid}: take-profit filled at +{ret:.2f}% (rule +{tp:g}%)"))
            if float(t.get("fees") or 0) > 0.45:
                out.append(("FEE_LEAK", "warn", f"{tid}: fees ${float(t['fees']):.2f} (expected ≈$0.25)"))
            prev_exit, prev_id = max(prev_exit, x_ms), tid
        else:
            prev_exit, prev_id = 10 ** 15, tid
        notional = float(t.get("entry_px") or 0) * float(t.get("qty") or 0)
        want = float(fc.get("notional_usd") or 250.0)
        if notional and not (0.8 * want <= notional <= 1.2 * want):
            out.append(("SIZE_DRIFT", "critical", f"{tid}: position ${notional:.0f} (approved ≈${want:.0f})"))
    return out


def forecast_checks(trips: list[dict[str, Any]], fc: dict[str, Any], now_ms: int) -> tuple[dict[str, Any], list[tuple[str, str, str]]]:
    out: list[tuple[str, str, str]] = []
    nets = [float(t.get("net") or 0) for t in sorted(trips, key=lambda t: int(t.get("exit_ms") or 0))]
    n = len(nets)
    eq = peak = dd = 0.0
    streak = worst_streak = 0
    for x in nets:
        eq += x; peak = max(peak, eq); dd = max(dd, peak - eq)
        streak = streak + 1 if x < 0 else 0
        worst_streak = max(worst_streak, streak)
    net28 = sum(float(t.get("net") or 0) for t in trips if int(t.get("exit_ms") or 0) >= now_ms - 28 * 86400_000)
    wins = [x for x in nets if x > 0]
    st = {"trades": n, "net": round(sum(nets), 2), "mean": round(sum(nets) / n, 3) if n else None,
          "win_pct": round(len(wins) / n * 100, 1) if n else None, "max_drawdown": round(dd, 2),
          "current_losing_streak": streak, "worst_losing_streak": worst_streak, "net_28d": round(net28, 2)}
    if worst_streak > int(fc["max_losing_streak"]):
        out.append(("LOSS_STREAK", "warn", f"{worst_streak} losses in a row (replay worst {fc['max_losing_streak']})"))
    if dd >= float(fc["drawdown_limit"]):
        out.append(("DRAWDOWN", "critical", f"drawdown ${dd:.2f} ≥ ${fc['drawdown_limit']:.0f} (replay worst ${fc['max_drawdown']:.0f})"))
    if net28 <= float(fc["month_p5"]):
        out.append(("BAD_MONTH", "critical", f"28-day net ${net28:+.2f} ≤ ${fc['month_p5']:+.0f} (replay 1-in-20 bad month)"))
    if n >= 30:
        se = float(fc["per_trade_std"]) / math.sqrt(n)
        if st["mean"] < float(fc["mean_per_trade"]) - 2 * se:
            out.append(("BELOW_FORECAST", "warn",
                        f"mean ${st['mean']:+.2f}/trade over {n} trades vs forecast ${fc['mean_per_trade']:+.2f} (−2SE ${fc['mean_per_trade'] - 2 * se:+.2f})"))
    return st, out


def approve(note: str, by: str = "operator") -> dict[str, Any]:
    snap = C.bridge_get("/api/scanner/snapshot")
    status = C.bridge_get("/api/status")
    meta = snap.get("scanner") or {}
    prev = C.load_json(_approved_path(), {})
    rec = {
        "approved_at": C.now_iso(), "approved_ms": int(time.time() * 1000), "by": by, "note": note,
        "mode": str(status.get("mode") or "unknown"), "knobs": knob_snapshot(meta),
        "code": code_hashes(), "env": env_snapshot(),
        "forecast": prev.get("forecast") or DEFAULT_FORECAST,
        "since_ms": prev.get("since_ms") if prev.get("knobs", {}).get("scanner_variant") == meta.get("scanner_variant") else int(time.time() * 1000),
    }
    rec["since_ms"] = rec["since_ms"] or rec["approved_ms"]
    C.save_json(_approved_path(), rec)
    for code in ("CONFIG_DRIFT", "MODE_DRIFT", "CODE_DRIFT", "ENV_DRIFT", "PLUMBING_CHANGED", "NOT_APPROVED"):
        C.clear_alert(AGENT, code)
    C.alert(AGENT, "info", "APPROVED", f"strategy {rec['knobs'].get('scanner_variant')} on {rec['mode']} approved: {note}", dedupe_s=0)
    return rec


def run() -> int:
    ap = C.load_json(_approved_path(), None)
    checks: list[dict[str, Any]] = []

    def add(code: str, level: str, detail: str) -> None:
        checks.append({"check": code, "level": level, "detail": detail})

    if not ap:
        C.alert(AGENT, "warn", "NOT_APPROVED", "no approved strategy on file — run: desk-agents.sh approve \"note\"", dedupe_s=86400)
        C.write_report(AGENT, {"status": "WARN", "headline": "no approved strategy on file", "checks": []},
                       "# Strategy sentinel\n\nNo approved strategy on file.\n")
        return 0
    try:
        snap = C.bridge_get("/api/scanner/snapshot")
        status = C.bridge_get("/api/status")
    except C.BridgeError as e:
        C.log.warning("strategy_sentinel: bridge miss: %s", e)
        C.write_report(AGENT, {"status": "WARN", "headline": f"bridge unreachable: {e}", "checks": []},
                       f"# Strategy sentinel\n\nBridge unreachable: {e}\n")
        return 0
    meta = snap.get("scanner") or {}
    mode = str(status.get("mode") or "unknown")
    knobs = knob_snapshot(meta)
    fc = dict(DEFAULT_FORECAST, **(ap.get("forecast") or {}))

    d = diff(ap["knobs"], knobs)
    add("CONFIG", "critical" if d else "ok", "; ".join(d) if d else f"{knobs.get('scanner_variant')} knobs match approval")
    add("MODE", "critical" if mode != ap["mode"] else "ok",
        f"running {mode}, approved {ap['mode']}" if mode != ap["mode"] else f"{mode} as approved")
    hashes = code_hashes()
    strat = [f for f in STRATEGY_FILES if hashes.get(f) != ap["code"].get(f)]
    plumb = [f for f in PLUMBING_FILES if hashes.get(f) != ap["code"].get(f)]
    add("CODE", "critical" if strat else "ok", f"strategy files changed since approval: {', '.join(strat)}" if strat else "strategy code unchanged")
    if plumb:
        add("PLUMBING", "warn", f"changed since approval (review, then approve): {', '.join(plumb)}")
    ed = diff(ap["env"], env_snapshot())
    add("ENV", "critical" if ed else "ok", "; ".join(ed) if ed else "settings unchanged")

    lvl, det = market_data_check(meta)
    add("MARKET_DATA", lvl, det)

    since_ms = int(ap.get("since_ms") or ap["approved_ms"])
    ctxs = entry_contexts(since_ms / 1000.0)
    bad_rules = []
    for c in ctxs:
        b = rule_breaches(c, ap["knobs"])
        if b:
            bad_rules.append(f"{c['symbol']} {time.strftime('%m-%d %H:%M', time.gmtime(c['ts']))}: {'; '.join(b)}")
    add("RULES", "critical" if bad_rules else "ok",
        " | ".join(bad_rules[-5:]) if bad_rules else f"{len(ctxs)} entries since approval, all inside the rules")

    led = C.load_json(C.agent_dir() / "ledger.json", {"trips": {}})
    trips = L.closed_trips(led, mode, since_ms)
    open_trips = [t for t in (led.get("trips") or {}).values()
                  if t.get("status") == "open" and t.get("mode") == mode and int(t.get("entry_ms") or 0) >= since_ms]
    ctx_ts = [c["ts"] for c in ctxs]
    untracked = [t for t in trips + open_trips
                 if not any(abs(int(t["entry_ms"]) / 1000.0 - x) < 120 for x in ctx_ts)]
    if untracked:
        add("UNTRACKED", "warn", f"{len(untracked)} trade(s) with no ENTRY_CONTEXT (manual / adopted?): "
            + ", ".join(t.get("id") or t.get("symbol") for t in untracked[-4:]))
    tc = trade_checks(trips, open_trips, ap["knobs"], fc)
    by_code: dict[str, list[tuple[str, str]]] = {}
    for code, lvl, det in tc:
        by_code.setdefault(code, []).append((lvl, det))
    for code in ("COOLDOWN", "ONE_SLOT", "LONG_LEG", "SIZE_DRIFT", "STOP_SLIPPAGE", "TP_SHORTFALL", "FEE_LEAK"):
        rows = by_code.get(code) or []
        if rows:
            lvl = "critical" if any(r[0] == "critical" for r in rows) else "warn"
            add(code, lvl, f"{len(rows)}× — " + " | ".join(r[1] for r in rows[-3:]))
    if not tc:
        add("LEAKS", "ok", f"{len(trips)} closed trade(s): no stop slippage, size, fee, cooldown or overlap issues")
    st, fcheck = forecast_checks(trips, fc, int(time.time() * 1000))
    for code, lvl, det in fcheck:
        add(code, lvl, det)
    if not fcheck:
        add("FORECAST", "ok", f"{st['trades']} trades, net ${st['net']:+.2f}, DD ${st['max_drawdown']:.2f}, "
            f"worst streak {st['worst_losing_streak']} — inside the replay range")

    worst = "CRITICAL" if any(c["level"] == "critical" for c in checks) else (
        "WARN" if any(c["level"] == "warn" for c in checks) else "OK")
    live_codes = {c["check"] for c in checks if c["level"] in ("critical", "warn")}
    for c in checks:
        if c["level"] in ("critical", "warn"):
            C.alert(AGENT, c["level"], c["check"], c["detail"], dedupe_s=6 * 3600)
    for code in ("CONFIG", "MODE", "CODE", "ENV", "RULES", "MARKET_DATA", "UNTRACKED", "PLUMBING", "COOLDOWN", "ONE_SLOT", "LONG_LEG",
                 "SIZE_DRIFT", "STOP_SLIPPAGE", "TP_SHORTFALL", "FEE_LEAK", "LOSS_STREAK", "DRAWDOWN", "BAD_MONTH",
                 "BELOW_FORECAST"):
        if code not in live_codes:
            C.clear_alert(AGENT, code)
    issues = [c for c in checks if c["level"] != "ok"]
    headline = (f"{knobs.get('scanner_variant')} on {mode}: " +
                ("all locked · " if worst == "OK" else f"{len(issues)} issue(s): {', '.join(c['check'] for c in issues)} · ") +
                f"{st['trades']} trades ${st['net']:+.2f} since {time.strftime('%m-%d', time.gmtime(since_ms / 1000))}")
    report = {"status": worst, "headline": headline, "mode": mode, "approved_at": ap["approved_at"],
              "knobs": knobs, "stats": st, "forecast": fc, "checks": checks}
    md = (f"# Strategy sentinel — {C.now_iso()}\n\n**{headline}**\n\n"
          + "\n".join(f"- {c['level'].upper():8} {c['check']}: {c['detail']}" for c in checks) + "\n")
    C.write_report(AGENT, report, md)
    # Findings travel as alerts/report; a non-zero exit would mark the timer unit failed.
    return 0


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "run"
    if cmd == "approve":
        rec = approve(argv[2] if len(argv) > 2 else "approved", by="operator")
        print("APPROVED", rec["knobs"].get("scanner_variant"), rec["mode"], rec["approved_at"])
        return 0
    return run()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
