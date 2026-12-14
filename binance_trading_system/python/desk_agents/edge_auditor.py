"""Edge auditor — daily verdict: are live results consistent with the tick-backtest forecast?

Verdicts (per book: mainnet and testnet are never mixed):
  COLLECTING        < 30 closed trades — too few to judge anything
  CONSISTENT        live mean within 2 standard errors of the forecast
  BELOW_FORECAST    live mean > 2 SE under the forecast → FIX (execution leak or market change)
  KILL              (≥100 trades and mean < 0 at 2 SE) or drawdown > 1.25 × backtest max DD
  ABOVE_FORECAST    > 2 SE over the forecast — check for luck before trusting it

Testnet prices are not the real market (Sep 23–29 testnet "wins" were −$12.43 on real prices),
so a testnet verdict is informational only.
"""
from __future__ import annotations

import math
import sys
from typing import Any

from . import common as C
from . import ledger as L

AGENT = "edge_auditor"


def stats(trips: list[dict[str, Any]]) -> dict[str, Any]:
    nets = [float(t.get("net") or 0) for t in trips]
    n = len(nets)
    if not n:
        return {"n": 0}
    mean = sum(nets) / n
    var = sum((x - mean) ** 2 for x in nets) / (n - 1) if n > 1 else 0.0
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x <= 0]
    eq = peak = dd = 0.0
    for x in nets:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    first = min(int(t.get("entry_ms") or 0) for t in trips)
    last = max(int(t.get("exit_ms") or 0) for t in trips)
    days = max(1.0, (last - first) / 86_400_000)
    reasons: dict[str, int] = {}
    for t in trips:
        r = str(t.get("reason") or "UNATTRIBUTED")
        reasons[r] = reasons.get(r, 0) + 1
    gross_win = sum(wins)
    gross_loss = -sum(losses)
    return {
        "n": n,
        "net": round(sum(nets), 2),
        "mean": round(mean, 4),
        "std": round(math.sqrt(var), 4),
        "win_pct": round(100 * len(wins) / n, 1),
        "avg_win": round(gross_win / len(wins), 2) if wins else None,
        "avg_loss": round(-gross_loss / len(losses), 2) if losses else None,
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss > 0 else None,
        "max_drawdown": round(dd, 2),
        "trades_per_day": round(n / days, 2),
        "fees": round(sum(float(t.get("fees") or 0) for t in trips), 2),
        "exit_reasons": reasons,
    }


def verdict(s: dict[str, Any], base: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    prim = base["replays"][base["primary"]]
    b_mean = float(prim["mean_per_trade"])
    b_std = float(base["per_trade_std"])
    n = int(s.get("n") or 0)
    if n < 30:
        return "COLLECTING", f"{n}/30 closed trades — too few to judge", {}
    se = b_std / math.sqrt(n)
    z_fc = (s["mean"] - b_mean) / se
    z_zero = s["mean"] / (max(s["std"], 1e-9) / math.sqrt(n))
    lo = b_mean * n - 2 * b_std * math.sqrt(n)
    hi = b_mean * n + 2 * b_std * math.sqrt(n)
    detail = {"z_vs_forecast": round(z_fc, 2), "z_vs_zero": round(z_zero, 2),
              "expected_net_range": [round(lo, 2), round(hi, 2)], "forecast_mean": b_mean}
    dd_cap = 1.25 * float(prim["max_drawdown"])
    if s["max_drawdown"] > dd_cap:
        return "KILL", f"drawdown {s['max_drawdown']:.2f} > 1.25 × backtest max DD ({dd_cap:.2f})", detail
    if n >= 100 and z_zero < -2:
        return "KILL", f"mean {s['mean']:+.2f}/trade is below zero at 2σ after {n} trades", detail
    if z_fc < -2:
        return "BELOW_FORECAST", f"mean {s['mean']:+.2f} vs forecast {b_mean:+.2f} (z {z_fc:.1f}) — fix or explain", detail
    if z_fc > 2:
        return "ABOVE_FORECAST", f"mean {s['mean']:+.2f} vs forecast {b_mean:+.2f} (z {z_fc:+.1f}) — check for luck", detail
    return "CONSISTENT", f"net {s['net']:+.2f} inside expected {lo:+.2f}..{hi:+.2f} for {n} trades", detail


def run() -> int:
    base = C.load_json(C.agent_dir() / "baseline.json", None)
    if not base:
        C.alert(AGENT, "warn", "NO_BASELINE", "baseline.json missing — run desk-agents.sh baseline", dedupe_s=86400)
        return 1
    try:
        led = L.refresh()
    except C.BridgeError as e:
        led = C.load_json(C.agent_dir() / "ledger.json", {"trips": {}})
        C.alert(AGENT, "warn", "LEDGER_STALE", f"could not refresh fills: {e}", dedupe_s=86400)
    since = C.env_float("EDGE_AUDIT_SINCE_MS", 0)
    books = {}
    for mode in ("mainnet", "live", "testnet"):
        trips = L.closed_trips(led, mode, int(since))
        if not trips:
            continue
        s = stats(trips)
        v, why, det = verdict(s, base)
        books[mode] = {"stats": s, "verdict": v, "why": why, **det,
                       "informational_only": mode == "testnet"}
    st = C.load_json(C.agent_dir() / "edge-state.json", {})
    for mode, b in books.items():
        prev = st.get(mode)
        if prev != b["verdict"]:
            sev = "critical" if b["verdict"] == "KILL" and mode != "testnet" else "warn" if b["verdict"] in ("KILL", "BELOW_FORECAST") else "info"
            C.alert(AGENT, sev, f"VERDICT_{mode.upper()}",
                    f"{mode}: {prev or 'none'} → {b['verdict']} — {b['why']}", dedupe_s=0)
            st[mode] = b["verdict"]
    C.save_json(C.agent_dir() / "edge-state.json", st)

    prim = base["replays"][base["primary"]]
    main_book = books.get("mainnet") or books.get("live") or books.get("testnet")
    headline = (f"{main_book['verdict']} — {main_book['why']}" if main_book else "no closed trades yet")
    report = {"status": main_book["verdict"] if main_book else "COLLECTING", "headline": headline,
              "books": books, "forecast": {"replay": base["primary"], **prim,
                                           "per_trade_std": base["per_trade_std"]}, "note": base.get("note")}
    md = [f"# Edge auditor — {C.now_iso()}\n", f"**{headline}**\n",
          f"Forecast ({prim['label']}): {prim['mean_per_trade']:+.2f}/trade, PF {prim['profit_factor']}, "
          f"max DD {prim['max_drawdown']}, {prim['trades_per_day']} trades/day. {base.get('note', '')}\n"]
    for mode, b in books.items():
        s = b["stats"]
        md.append(f"## {mode}{' (informational — testnet prices are not the real market)' if b['informational_only'] else ''}\n"
                  f"- Verdict: **{b['verdict']}** — {b['why']}\n"
                  f"- Trades {s['n']} · net {s['net']:+.2f} · mean {s['mean']:+.2f} · win {s['win_pct']}% · "
                  f"PF {s['profit_factor']} · max DD {s['max_drawdown']} · fees {s['fees']}\n"
                  f"- Avg win {s['avg_win']} / avg loss {s['avg_loss']} (backtest {base['avg_win']} / {base['avg_loss']})\n"
                  f"- Exits: {s['exit_reasons']}\n")
    C.write_report(AGENT, report, "\n".join(md))
    return 0


if __name__ == "__main__":
    C.configure_logging()
    sys.exit(run())
