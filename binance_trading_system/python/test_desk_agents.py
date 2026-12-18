"""Desk agents: ledger, risk guardian, reconciler checks, execution quality, edge auditor."""
from __future__ import annotations

import json
import os
import tempfile
import time

TMP = tempfile.mkdtemp(prefix="desk-agents-")
os.environ["DESK_AGENTS_DIR"] = os.path.join(TMP, "agents")
os.environ["RISK_GUARD_FILE"] = os.path.join(TMP, "risk-guard.json")
os.environ["DESK_AGENTS_TRADES_LOG"] = os.path.join(TMP, "trades.log")
os.environ["DESK_AGENTS_LOG"] = os.path.join(TMP, "agents.log")
os.environ.pop("TELEGRAM_BOT_TOKEN", None)

from desk_agents import common as C  # noqa: E402
from desk_agents import edge_auditor as E  # noqa: E402
from desk_agents import execution_quality as X  # noqa: E402
from desk_agents import ledger as L  # noqa: E402
from desk_agents import make_baseline as MB  # noqa: E402
from desk_agents import reconciler as R  # noqa: E402
from desk_agents import risk_guardian as G  # noqa: E402

# Dec 14 2026 testnet fills, as /api/logs serves them
T0 = 1797219000000


def f(t, oid, sym, side, qty, px, pnl, comm, dt):
    return {"ticket": t, "order_id": oid, "symbol": sym, "type": side, "volume": qty, "price": px,
            "profit": pnl, "commission": comm, "position_side": "SHORT", "time": T0 + dt}


FILLS = [
    f(1, 10, "SAPIENUSDT", "SELL", 6063, 0.041, 0, 0.1243, 0),
    f(2, 11, "SAPIENUSDT", "BUY", 2, 0.04429, -0.00658, 0.00004, 600_000),
    f(3, 11, "SAPIENUSDT", "BUY", 120, 0.04429, -0.3948, 0.00266, 600_000),
    f(4, 11, "SAPIENUSDT", "BUY", 113, 0.0443, -0.3729, 0.0025, 600_000),
    f(5, 11, "SAPIENUSDT", "BUY", 118, 0.0443, -0.3894, 0.00261, 600_000),
    f(6, 11, "SAPIENUSDT", "BUY", 5710, 0.04431, -18.9001, 0.1265, 600_000),
    f(7, 12, "SAPIENUSDT", "SELL", 5880, 0.04252, 0, 0.125, 4_000_000),
    f(8, 13, "SAPIENUSDT", "BUY", 5880, 0.04598, -20.3448, 0.1352, 10_900_000),
    f(9, 14, "MIRAUSDT", "SELL", 7716, 0.0324, 0, 0.125, 12_000_000),
]


def test_ledger_round_trips() -> None:
    trips = L.round_trips(FILLS + FILLS[:3])  # duplicates ignored
    closed = [t for t in trips if t["status"] == "closed"]
    assert len(closed) == 2 and len(trips) == 3, trips
    a = closed[0]
    assert a["fills"] == 6 and abs(a["qty"] - 6063) < 1e-9
    assert abs(a["gross"] - (-20.06378)) < 1e-6
    assert abs(a["net"] - (-20.06378 - 0.25851)) < 1e-4, a["net"]
    assert abs(a["ret_pct"] - (-8.04)) < 0.05, a["ret_pct"]
    total = sum(t["net"] for t in closed) - 0.125  # + MIRA entry fee still open
    assert abs(total - (-41.05)) < 0.01, total


def test_reason_attribution() -> None:
    trips = [t for t in L.round_trips(FILLS) if t["status"] == "closed"]
    ex = trips[0]["exit_ms"] / 1000.0
    L.attach_reasons(trips, [(ex + 1, "SAPIENUSDT", "INVALIDATION")])
    assert trips[0]["reason"] == "INVALIDATION"
    assert trips[1]["reason"] == "UNATTRIBUTED"


def test_guardian_rules() -> None:
    lim = {"daily_loss_usd": 60, "max_drawdown_usd": 150, "max_consec_losses": 3, "symbol_repeat_block": 0}
    st = {"peak_equity": 5000.0}
    trips = [{"net": -20, "exit_ms": 1}, {"net": -20, "exit_ms": 2}]
    snap = {"equity": 4958.95, "floating": 0.0, "day_net": -41.05, "trips": trips, "day": "2026-12-14"}
    assert G.evaluate(snap, st, lim) == []
    snap = {"equity": 4930.0, "floating": -20.0, "day_net": -41.05, "trips": trips, "day": "2026-12-14"}
    rules = [r for r, *_ in G.evaluate(snap, st, lim)]
    assert rules == ["DAILY_LOSS"], rules
    st["ack_day"] = "2026-12-14"
    assert G.evaluate(snap, st, lim) == []
    snap = {"equity": 4840.0, "floating": 0, "day_net": 0, "trips": trips + [{"net": -1, "exit_ms": 3}], "day": "x"}
    rules = [r for r, *_ in G.evaluate(snap, st, lim)]
    assert rules == ["DRAWDOWN", "LOSS_STREAK"], rules
    st["streak_reset_ms"] = 2
    assert [r for r, *_ in G.evaluate(snap, st, lim)] == ["DRAWDOWN"]
    # option A: room under the $60 limit smaller than one $21 stop
    lim2 = dict(lim, stop_reserve_usd=21, max_consec_losses=0)
    st2 = {"peak_equity": 5000.0}
    snap = {"equity": 4990.0, "floating": 0.0, "day_net": -38.0, "trips": [], "day": "d1"}
    assert G.evaluate(snap, st2, lim2) == []
    snap["day_net"] = -41.0
    assert [r for r, *_ in G.evaluate(snap, st2, lim2)] == ["DAILY_ROOM"]
    snap["day_net"] = -61.0
    assert [r for r, *_ in G.evaluate(snap, st2, lim2)] == ["DAILY_LOSS"]


def test_halt_file_drives_scanner_gate() -> None:
    import momentum_scanner as M

    M.RISK_GUARD_PATH = os.environ["RISK_GUARD_FILE"]
    assert G.halt("test breach", "TEST") is True
    assert G.halt("again", "TEST") is False  # already halted, no second alert
    M._risk_guard_cache[0] = 0.0
    assert M.risk_guard_state().get("halted") is True
    g = G.read_guard()
    g["halted"] = False
    g["symbol_blocks"] = {"SAPIENUSDT": {"until_ms": int(time.time() * 1000) + 60_000}}
    G.write_guard(g)
    M._risk_guard_cache[0] = 0.0
    st = M.risk_guard_state()
    assert not st.get("halted") and "SAPIENUSDT" in st["symbol_blocks"]
    alerts = C.recent_alerts()
    assert alerts and alerts[0]["code"] == "HALT_TEST"
    # a corrupt file never blocks trading
    with open(os.environ["RISK_GUARD_FILE"], "w") as fh:
        fh.write("{not json")
    M._risk_guard_cache[0] = 0.0
    assert M.risk_guard_state() == {}


def test_symbol_repeat_block() -> None:
    now = T0 + 11_000_000
    trips = [{"symbol": "SAPIENUSDT", "reason": "INVALIDATION", "net": -20, "exit_ms": T0 + 600_000},
             {"symbol": "SAPIENUSDT", "reason": "INVALIDATION", "net": -20, "exit_ms": T0 + 10_900_000}]
    b = G.symbol_blocks(trips, now)
    assert "SAPIENUSDT" in b and b["SAPIENUSDT"]["until_ms"] == T0 + 10_900_000 + 86_400_000


def test_reconciler_checks() -> None:
    pos = [{"symbol": "MIRAUSDT", "positionSide": "SHORT", "type": "SELL", "volume": 7716}]
    assert R.check_tp(pos, {}) == ["MIRAUSDT"]
    assert R.check_tp(pos, {"MIRAUSDT": [{"type": "TAKE_PROFIT_MARKET", "side": "BUY"}]}) == []
    assert R.check_tp(pos, {"MIRAUSDT": [{"type": "TAKE_PROFIT_MARKET", "side": "SELL"}]}) == ["MIRAUSDT"]
    day = C.utc_day(T0)
    cal = {"days": [{"date": day, "pnl": -41.05}]}
    fills_net, cal_net = R.history_vs_calendar(FILLS, cal, day)
    assert cal_net == -41.05
    assert abs(fills_net - (-41.05)) < 0.02, fills_net


def test_execution_quality_from_log() -> None:
    t = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 600))
    lines = [
        f"{t} INFO [execution_engine] EXEC_OK coin=MIRAUSDT side=SELL qty=7716.0 fill=0.0324 ref=0.03242 leg=SHORT order_id=1 latency_ms=267.6 signal_to_ack_ms=267.8 retries=0 manual=False",
        f"{t} INFO [execution_engine] EXEC_TP_OK coin=MIRAUSDT tp=0.02916 order=2",
        f"{t} INFO [execution_engine] EXEC_OK coin=SAPIENUSDT side=SELL qty=1 fill=0.041 ref=0.04123 leg=SHORT order_id=3 latency_ms=274 signal_to_ack_ms=274 retries=0 manual=False",
        f"{t} INFO [execution_engine] EXEC_TP_SKIP coin=SAPIENUSDT already_flat",
        f"{t} ERROR [execution_engine] EXEC_FAIL ts=1 coin=MIRAUSDT side=SELL qty=7812.5 http=None binance=None reason=uncertain_fill:Remote end closed connection without response retry=no_retry_outcome_unknown",
        f"{t} WARNING [momentum_scanner] scanner close incomplete SAPIENUSDT reason=INVALIDATION error=x remaining=None — state preserved",
    ]
    with open(os.environ["DESK_AGENTS_TRADES_LOG"], "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    raw = X.collect(time.time() - 3600)
    d = X.summarize(raw, [], time.time() - 3600, 8.0)
    assert d["entries"] == 2 and d["entry_failures"] == 1 and d["failure_causes"] == {"connection": 1}
    assert d["tp_coverage_pct"] == 50.0, d
    assert d["slippage_bps"]["worst"] == round((0.04123 - 0.041) / 0.04123 * 1e4, 2)
    assert d["close_retries"] == 1
    trips = [{"exit_ms": int(time.time() * 1000), "reason": "INVALIDATION", "ret_pct": -8.14}]
    assert X.stop_overshoot(trips, 0, 8.0) == [0.14]


def test_execq_acknowledge() -> None:
    def ts(dt):
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() + dt))

    def entry(t, coin, tp_ok):
        out = [f"{t} INFO [execution_engine] EXEC_OK coin={coin} side=SELL qty=1 fill=1.0 ref=1.0 leg=SHORT "
               f"order_id=1 latency_ms=200 signal_to_ack_ms=200 retries=0 manual=False"]
        out.append(f"{t} INFO [execution_engine] EXEC_TP_OK coin={coin} tp=0.9 order=2" if tp_ok
                   else f"{t} INFO [execution_engine] EXEC_TP_SKIP coin={coin} already_flat")
        return out

    log = os.environ["DESK_AGENTS_TRADES_LOG"]
    with open(log, "w", encoding="utf-8") as fh:
        fh.write("\n".join(entry(ts(-900), "OLDUSDT", False)) + "\n")
    rep = C.agent_dir() / "reports" / "execution_quality.json"
    X.run()
    assert C.load_json(rep, {})["status"] == "CRITICAL"
    X.acknowledge("TP skip bug fixed")
    r = C.load_json(rep, {})
    assert r["status"] == "OK" and r["acknowledged"]["excluded_entries"] == 1, r
    assert r["last_7d"]["entries"] == 1  # history kept
    # a new entry that misses its TP turns it red again — the ack cannot hide new failures
    with open(log, "a", encoding="utf-8") as fh:
        fh.write("\n".join(entry(ts(2), "NEWUSDT", False)) + "\n")
    X.run()
    assert C.load_json(rep, {})["status"] == "CRITICAL"
    with open(log, "w", encoding="utf-8") as fh:
        fh.write("\n".join(entry(ts(-900), "OLDUSDT", False) + entry(ts(2), "GOODUSDT", True)) + "\n")
    X.run()
    r = C.load_json(rep, {})
    assert r["status"] == "OK" and r["last_24h"]["tp_coverage_pct"] == 100.0, r
    os.remove(C.agent_dir() / "execq-ack.json")


def test_edge_auditor_verdicts() -> None:
    base = MB.build()
    assert 15 < base["per_trade_std"] < 30, base["per_trade_std"]
    mk = lambda nets: [{"net": x, "entry_ms": i * 3_600_000, "exit_ms": i * 3_600_000 + 1, "reason": "X"}
                       for i, x in enumerate(nets)]
    v, *_ = E.verdict(E.stats(mk([-20, -20])), base)
    assert v == "COLLECTING"
    ok = mk([25, -21] * 20)
    v, *_ = E.verdict(E.stats(ok), base)
    assert v == "CONSISTENT", v
    bad = mk([25, -21, -21, -21] * 30)
    v, why, _ = E.verdict(E.stats(bad), base)
    assert v == "KILL", (v, why)


def test_tp_restore_on_adopted_short() -> None:
    import momentum_scanner as M

    class Conn:
        cfg = type("Cfg", (), {"paper": False})()

        def __init__(self, orders):
            self.orders, self.placed = orders, []

        def open_orders(self, sym):
            return self.orders

        def place_tp_market(self, sym, side, tp, qty, *, client_id):
            self.placed.append((sym, side, tp, qty, client_id))
            return {"ok": True, "order_id": 99}

    class Fake:
        pass

    os.environ["SCANNER_EXEC"] = "1"
    os.environ.pop("FORWARD_DRY_RUN", None)
    coin = M.CoinStrategy(symbol="MIRAUSDT", price=0.0325)
    coin.short = M.LegPosition(side="SELL", entry=0.0324, qty=7716, leverage=5, magic=1, tp_price=0.02916)
    s = Fake()
    s._coins, s._connector = {"MIRAUSDT": coin}, Conn([])
    M.MomentumScanner._ensure_short_tp_orders(s, {"MIRAUSDT"})
    assert s._connector.placed == [("MIRAUSDT", "SELL", 0.02916, 7716.0, s._connector.placed[0][4])]
    assert len(s._connector.placed[0][4]) <= 36
    M.MomentumScanner._ensure_short_tp_orders(s, {"MIRAUSDT"})
    assert len(s._connector.placed) == 1  # done once, not every reconcile
    # a failed close cancelled the TP: after the retry window it is re-checked and put back
    s._tp_restore["MIRAUSDT"]["ts"] -= M.TP_RESTORE_RETRY_S + 1
    M.MomentumScanner._ensure_short_tp_orders(s, {"MIRAUSDT"})
    assert len(s._connector.placed) == 2, s._connector.placed
    # existing TP → nothing placed; price through TP → nothing placed; exec off → nothing
    s2 = Fake()
    s2._coins, s2._connector = {"MIRAUSDT": coin}, Conn([{"type": "TAKE_PROFIT_MARKET", "side": "BUY"}])
    M.MomentumScanner._ensure_short_tp_orders(s2, {"MIRAUSDT"})
    assert s2._connector.placed == []
    coin.price = 0.029
    s3 = Fake()
    s3._coins, s3._connector = {"MIRAUSDT": coin}, Conn([])
    M.MomentumScanner._ensure_short_tp_orders(s3, {"MIRAUSDT"})
    assert s3._connector.placed == []
    coin.price = 0.0325
    os.environ["SCANNER_EXEC"] = "0"
    s4 = Fake()
    s4._coins, s4._connector = {"MIRAUSDT": coin}, Conn([])
    M.MomentumScanner._ensure_short_tp_orders(s4, {"MIRAUSDT"})
    assert s4._connector.placed == []
    os.environ.pop("SCANNER_EXEC", None)


def test_telegram_commands() -> None:
    from desk_agents import risk_guardian as G
    from desk_agents import telegram_bot as T

    def fake_bridge(path, params=None, timeout=15.0):
        if path == "/api/status":
            return {"mode": "testnet", "can_execute": True, "account": {"balance": 4983.1, "profit": 0}}
        if path == "/api/trade-calendar":
            return {"ok": True, "days": [{"date": C.utc_day(), "pnl": -16.47, "trades": 3, "gross": -15.72, "fees": -0.76}]}
        if path == "/api/positions":
            return {"positions": [{"symbol": "MIRAUSDT", "leg": "SHORT", "volume": 7716, "price_open": 0.0324, "profit": 3.1}]}
        if path == "/api/logs":
            return {"deals": []}
        raise C.BridgeError("down")

    orig = C.bridge_get
    C.bridge_get = fake_bridge
    try:
        g = G.read_guard()
        g["halted"] = False
        G.write_guard(g)
        assert "Entries allowed" in T.handle("/status", by="t")
        pnl = T.handle("/pnl", by="t")
        assert "-16.47" in pnl and "MIRAUSDT SHORT" in pnl, pnl
        assert "/halt" in T.handle("/help", by="t") and "Unknown" in T.handle("/foo", by="t")
        assert "Halted" in T.handle("/halt news spike", by="t")
        assert G.read_guard().get("halted") is True
        assert "ENTRIES HALTED" in T.handle("/status@bilshenz_bot", by="t")
        assert "confirm" in T.handle("/resume", by="t")  # needs explicit confirm
        assert G.read_guard().get("halted") is True
        r = T.handle("/resume confirm", by="t")
        assert G.read_guard().get("halted") is False, r
        assert "Not halted" in T.handle("/resume", by="t")
        assert "risk_guardian" in T.handle("/report nope", by="t")
    finally:
        C.bridge_get = orig


def test_ceo_brief() -> None:
    from desk_agents import telegram_bot as T

    now = 1797292800.0 + 7 * 3600  # 2026-12-15 07:00 UTC → brief covers Dec 14
    day_ms = 1797206400000  # 2026-12-14 00:00 UTC
    trips = [
        {"symbol": "SAPIENUSDT", "net": -20.32, "reason": "INVALIDATION", "exit_ms": day_ms + 3_600_000 * 4},
        {"symbol": "SAPIENUSDT", "net": -20.60, "reason": "INVALIDATION", "exit_ms": day_ms + 3_600_000 * 7},
        {"symbol": "MIRAUSDT", "net": 24.45, "reason": "SHORT_TP", "exit_ms": day_ms + 3_600_000 * 9},
        {"symbol": "OLDUSDT", "net": 5.0, "reason": "SHORT_TP", "exit_ms": day_ms - 3_600_000 * 30},
    ]
    cal = {"total_pnl": -11.47, "days": [{"date": "2026-12-14", "pnl": -16.47, "trades": 3},
                                         {"date": "2026-12-12", "pnl": 5.0, "trades": 1}]}
    reports = {
        "risk_guardian": {"status": "OK", "headline": "OK", "peak_equity": 5000, "drawdown": 16.7,
                          "limits": {"max_drawdown_usd": 150}, "ts": "2026-12-15T06:59:00Z"},
        "reconciler": {"status": "OK", "headline": "all checks match", "ts": "2026-12-15T06:55:00Z"},
        "execution_quality": {"status": "CRITICAL", "headline": "TP 0%", "ts": "2026-12-15T06:07:00Z",
                              "issues": [{"severity": "critical", "message": "only 0.0% of entries got an exchange TP"}]},
        "edge_auditor": {"status": "COLLECTING", "headline": "COLLECTING — 3/30",
                         "forecast": {"mean_per_trade": 0.31, "profit_factor": 1.03}},
    }
    status = {"mode": "testnet", "can_execute": True, "account": {"balance": 4983.34, "profit": 0}}
    alerts = [{"ts": "2026-12-14T09:02:17Z", "severity": "critical", "agent": "risk_guardian",
               "code": "HALT_MANUAL", "message": "test"}]
    b = T.build_brief(now=now, status=status, cal=cal, positions=[], reports=reports, guard={},
                      trips=trips, alerts=alerts)
    assert "2026-12-14" in b and "Trading ON" in b and "Testnet" in b
    assert "Yesterday -16.47 (3 trades)" in b and "7 days -11.47 (4)" in b, b
    assert "3 closed · 1 won · 2 lost (33% win)" in b and "Best MIRAUSDT +24.45" in b
    assert "INVALIDATION 2, SHORT_TP 1" in b
    assert "1 total · 1 critical" in b
    assert "Execution: only 0.0% of entries got an exchange TP" in b
    # halted + bridge down + KILL → all become actions
    reports["edge_auditor"]["status"] = "KILL"
    b = T.build_brief(now=now, status=None, cal=None, positions=None, reports=reports,
                      guard={"halted": True, "reason": "DAILY_LOSS"}, trips=[], alerts=[])
    assert "ENTRIES HALTED" in b and "/resume" in b and "KILL" in b and "No trades closed" in b
    # clean day → no action
    reports["edge_auditor"]["status"] = "COLLECTING"
    reports["execution_quality"] = {"status": "OK", "headline": "ok", "ts": "2026-12-15T06:07:00Z"}
    b = T.build_brief(now=now, status=status, cal=cal, positions=[], reports=reports, guard={},
                      trips=trips, alerts=[])
    assert "None — bot running inside limits" in b, b


def test_agent_views() -> None:
    from desk_agents import telegram_bot as T

    now = 1797292800.0
    ts = "2026-12-15T00:00:00Z"
    reports = {
        "risk_guardian": {"status": "OK", "ts": ts, "day_total": -50.0, "drawdown": 10, "loss_streak": 2,
                          "limits": {"daily_loss_usd": 60, "max_drawdown_usd": 150, "max_consec_losses": 6}},
        "reconciler": {"status": "WARN", "ts": ts, "checks": [
            {"check": "BRIDGE", "level": "ok"}, {"check": "TP_ORDER", "level": "warn", "detail": "no TP yet (grace)"}]},
        "execution_quality": {"status": "OK", "ts": ts, "issues": [], "last_24h": {
            "entries": 4, "entry_failures": 0, "tp_coverage_pct": 100.0, "slippage_bps": {"median": 3.2},
            "latency_ms": {"median": 270}, "stop_overshoot_pct": {"avg": 0.1}}},
        "edge_auditor": {"status": "COLLECTING", "ts": ts, "forecast": {"mean_per_trade": 0.31},
                         "books": {"testnet": {"stats": {"n": 3, "mean": -5.49}, "informational_only": True}}},
    }
    v = T.agent_views(reports, now)
    assert len(v) == 4, v
    assert "headroom 10.00 of 60" in v[0] and "Close to a limit" in v[0], v[0]
    assert "TP_ORDER — no TP yet (grace)" in v[1] and "Within grace" in v[1], v[1]
    assert "TP order placed on 100%" in v[2] and "3.2 bps" in v[2] and "Fills are clean" in v[2], v[2]
    assert "need 30" in v[3] and "-5.49/trade vs backtest +0.31" in v[3] and "cannot prove" in v[3], v[3]
    reports["risk_guardian"].update(status="HALTED", halt={"reason": "DAILY_LOSS"})
    reports["edge_auditor"]["status"] = "KILL"
    reports["risk_guardian"]["ts"] = "2026-12-14T20:00:00Z"
    v = T.agent_views(reports, now)
    assert "I halted new entries: DAILY_LOSS" in v[0] and "last ran 4h ago" in v[0], v[0]
    assert "stopping the bot" in v[3]
    assert T.agent_views({}, now) == ["No agent reports yet."]


def test_reconciler_balance_uses_binance_ledger() -> None:
    """Dec 14: bridge showed 4941.97 (stale REST) while Binance had 4952.75 — the check must use the
    exchange's own income ledger and never call a stale balance a mismatch."""
    state = {"bal": 4958.76, "stale": False, "income": 0.0}

    def fake(path, params=None, timeout=15.0):
        if path == "/api/status":
            return {"mode": "testnet", "connected": True, "can_execute": True,
                    "account": {"balance": state["bal"], **({"stale": True} if state["stale"] else {})}}
        if path == "/api/positions":
            return {"positions": []}
        if path == "/api/scanner/snapshot":
            return {"active_symbol": None, "last_tick_age_s": 0.5, "exec_block": None}
        if path == "/api/trade-calendar":
            return {"ok": True, "days": [], "total_pnl": 0}
        if path == "/api/logs":
            return {"deals": []}
        if path == "/api/income-summary":
            return {"ok": True, "total": state["income"], "by_type": {"REALIZED_PNL": state["income"]}}
        raise C.BridgeError(path)

    orig_get, orig_ref = C.bridge_get, L.refresh
    C.bridge_get, L.refresh = fake, (lambda mode: None)
    rep = C.agent_dir() / "reports" / "reconciler.json"
    statef = C.agent_dir() / "reconciler-state.json"
    try:
        if statef.exists():
            statef.unlink()
        R.run()  # baseline
        bal = lambda: next(c for c in C.load_json(rep, {})["checks"] if c["check"] == "BALANCE")
        assert bal()["level"] == "ok"
        state.update(bal=4952.75, income=-6.01)  # trades + fees + funding moved the wallet
        R.run()
        assert bal()["level"] == "ok" and "= Binance ledger" in bal()["detail"], bal()
        state.update(bal=4941.97, stale=True)  # stale bridge balance: unknown, not a mismatch
        R.run()
        assert bal()["level"] == "ok" and "stale" in bal()["detail"], bal()
        state.update(stale=False, bal=4940.0)  # real gap: only after it persists
        R.run()
        assert bal()["level"] == "ok" and "settling" in bal()["detail"], bal()
        st = C.load_json(statef, {})
        st["since"]["BALANCE"] -= 601
        C.save_json(statef, st)
        R.run()
        assert bal()["level"] == "critical", bal()
    finally:
        C.bridge_get, L.refresh = orig_get, orig_ref


def test_strategy_sentinel_rules() -> None:
    from desk_agents import strategy_sentinel as SS

    knobs = {"scanner_variant": "cand_a", "min_pct_24h": 22.0, "max_pct_24h": 40.0, "short_tp_pct": 10.0,
             "invalidation_pct": 8.0, "retrace_entry_pct": 3.0, "gain_threshold_pct": 5.0,
             "min_quote_vol_24h": 30e6, "invalidation_cooldown_s": 86400, "recovery_hedges_enabled": False,
             "one_trade_at_a_time": True, "max_retrace_entry_pct": 12.0}
    good = {"variant": "cand_a", "pct24h": 25.0, "vol24h": 50e6, "qual": 6.0, "retrace": 3.4}
    assert SS.rule_breaches(good, knobs) == []
    bad = dict(good, pct24h=21.0, vol24h=20e6, retrace=1.0)
    b = SS.rule_breaches(bad, knobs)
    assert len(b) == 3 and "24h" in b[0], b
    assert SS.diff({"a": 1, "b": 2.0}, {"a": 1, "b": 2.0}) == []
    assert SS.diff({"a": 1}, {"a": 2}) == ["a: 1 → 2"]
    h = 3600_000
    fc = SS.DEFAULT_FORECAST
    trips = [
        {"id": "X1", "symbol": "XUSDT", "leg": "SHORT", "entry_ms": 0, "exit_ms": 1 * h, "status": "closed",
         "reason": "INVALIDATION", "ret_pct": -8.1, "fees": 0.25, "entry_px": 1.0, "qty": 250, "net": -20.5},
        # back on the same coin 2h after the stop: cooldown breach
        {"id": "X2", "symbol": "XUSDT", "leg": "SHORT", "entry_ms": 3 * h, "exit_ms": 4 * h, "status": "closed",
         "reason": "SHORT_TP", "ret_pct": 9.9, "fees": 0.25, "entry_px": 1.0, "qty": 250, "net": 24.5},
        # opened before X3 closed: overlap; 10x size: size drift; bad stop fill: slippage
        {"id": "Y1", "symbol": "YUSDT", "leg": "SHORT", "entry_ms": 5 * h, "exit_ms": 7 * h, "status": "closed",
         "reason": "INVALIDATION", "ret_pct": -10.5, "fees": 0.25, "entry_px": 1.0, "qty": 2500, "net": -26},
        {"id": "Z1", "symbol": "ZUSDT", "leg": "SHORT", "entry_ms": 6 * h, "exit_ms": 8 * h, "status": "closed",
         "reason": "SHORT_TP", "ret_pct": 9.9, "fees": 0.25, "entry_px": 1.0, "qty": 250, "net": 24.5},
    ]
    codes = sorted({c for c, *_ in SS.trade_checks(trips, [], knobs, fc)})
    assert codes == ["COOLDOWN", "ONE_SLOT", "SIZE_DRIFT", "STOP_SLIPPAGE"], codes
    clean = [dict(trips[0]), dict(trips[3], entry_ms=30 * h, exit_ms=31 * h)]
    assert SS.trade_checks(clean, [], knobs, fc) == []
    losers = [{"net": -21.0, "exit_ms": i * h} for i in range(1, 16)]
    st, fx = SS.forecast_checks(losers, fc, 16 * h)
    got = {c for c, *_ in fx}
    assert {"LOSS_STREAK", "DRAWDOWN", "BAD_MONTH"} <= got, got
    assert st["worst_losing_streak"] == 15
    print("OK sentinel: rule breaches, config diff, cooldown/overlap/size/slippage, forecast drift")


def test_exchange_stop_restore() -> None:
    import momentum_scanner as M

    class Conn:
        cfg = type("Cfg", (), {"paper": False})()

        def __init__(self, orders):
            self.orders, self.tp, self.sl = orders, [], []

        def open_orders(self, sym):
            return self.orders

        def place_tp_market(self, sym, side, tp, qty, *, client_id):
            self.tp.append(tp)
            return {"ok": True, "order_id": 1}

        def place_sl_market(self, sym, side, sl, qty, *, client_id):
            self.sl.append((side, round(sl, 6), qty, len(client_id) <= 36))
            return {"ok": True, "order_id": 2}

    class Fake:
        pass

    os.environ["SCANNER_EXEC"] = "1"
    os.environ.pop("FORWARD_DRY_RUN", None)
    coin = M.CoinStrategy(symbol="MIRAUSDT", price=0.0331)
    coin.short = M.LegPosition(side="SELL", entry=0.033, qty=7575, leverage=5, magic=1, tp_price=0.0297)
    s = Fake()
    s._coins, s._connector = {"MIRAUSDT": coin}, Conn([])
    M.MomentumScanner._ensure_short_tp_orders(s, {"MIRAUSDT"})
    want = round(0.033 * (1 + M.PAIR_INVALIDATION_PCT / 100.0), 6)
    assert s._connector.sl == [("SELL", want, 7575.0, True)], s._connector.sl
    assert s._connector.tp == [0.0297]
    s2 = Fake()
    s2._coins, s2._connector = {"MIRAUSDT": coin}, Conn([{"type": "STOP_MARKET", "side": "BUY"},
                                                          {"type": "TAKE_PROFIT_MARKET", "side": "BUY"}])
    M.MomentumScanner._ensure_short_tp_orders(s2, {"MIRAUSDT"})
    assert s2._connector.sl == [] and s2._connector.tp == []
    print("OK exchange stop restored at the INVALIDATION level when missing; left alone when resting")


def test_log_reader_sees_every_rotation() -> None:
    """Dec 16: the ICNT entry rotated into a .gz and the sentinel called the trade untracked."""
    import gzip
    import tempfile
    import time as _t

    import desk_agents.common as C

    with tempfile.TemporaryDirectory() as d:
        base = os.path.join(d, "trades.log")
        ts = _t.strftime("%Y-%m-%dT%H:%M:%S", _t.localtime(_t.time() - 3600))
        newer = _t.strftime("%Y-%m-%dT%H:%M:%S", _t.localtime(_t.time() - 60))
        line = f"{ts} INFO [momentum_scanner] ENTRY_CONTEXT coin=ICNTUSDT\n"
        with gzip.open(base + ".2.gz", "wt", encoding="utf-8") as fh:
            fh.write(line)
        with open(base + ".2", "w", encoding="utf-8") as fh:
            fh.write(line)  # copied by logrotate: must count once
        with open(base, "w", encoding="utf-8") as fh:
            fh.write(f"{ts} INFO [momentum_scanner] scanner liquidity skip X vol24h=1 < min=2\n")
            fh.write(f"{newer} INFO [x] newest\n")
        old = os.environ.get("DESK_AGENTS_TRADES_LOG")
        os.environ["DESK_AGENTS_TRADES_LOG"] = base
        try:
            got = [m for *_x, m in C.iter_log(_t.time() - 7200)]
        finally:
            if old is None:
                os.environ.pop("DESK_AGENTS_TRADES_LOG", None)
            else:
                os.environ["DESK_AGENTS_TRADES_LOG"] = old
        assert got == ["ENTRY_CONTEXT coin=ICNTUSDT", "newest"], got
    print("OK agents read every rotated log once")


def test_sentinel_flags_stalled_market_data() -> None:
    from desk_agents.strategy_sentinel import market_data_check as chk

    assert chk({"scanner_variant": "cand_a", "market_stats_age_s": 180.0})[0] == "ok"
    assert chk({"scanner_variant": "cand_a", "market_stats_age_s": None})[0] == "warn"
    assert chk({"scanner_variant": "cand_a", "market_stats_age_s": 7200.0})[0] == "critical"
    print("OK sentinel flags stalled 24h stats")


def test_guardian_ignores_stale_floating_when_flat() -> None:
    """Dec 17: INIT stop counted twice (calendar -21.32 + stale floating -17.82) halted entries 9 h."""
    day = C.utc_day()
    book = {"positions": []}

    def fake(path, params=None, timeout=15.0):
        if path == "/api/status":
            return {"mode": "testnet", "account": {"balance": 4900.0, "profit": -17.82}}
        if path == "/api/trade-calendar":
            return {"ok": True, "days": [{"date": day, "pnl": -21.32}]}
        if path == "/api/positions":
            return {"ok": True, "stale": False, **book}
        raise C.BridgeError(path)

    orig = C.bridge_get
    C.bridge_get = fake
    old_env = {k: os.environ.get(k) for k in ("RISK_DAILY_LOSS_USD", "RISK_STOP_RESERVE_USD")}
    os.environ.update(RISK_DAILY_LOSS_USD="60", RISK_STOP_RESERVE_USD="21")
    try:
        G.write_guard({})
        G.run()
        assert not G.read_guard().get("halted"), G.read_guard()
        book["positions"] = [{"symbol": "INITUSDT", "volume": 1246}]  # live book: floating is real
        G.run()
        assert G.read_guard().get("halted") and G.read_guard().get("rule") == "DAILY_ROOM", G.read_guard()
    finally:
        C.bridge_get = orig
        G.write_guard({})
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


if __name__ == "__main__":
    test_guardian_ignores_stale_floating_when_flat()
    test_sentinel_flags_stalled_market_data()
    test_log_reader_sees_every_rotation()
    test_exchange_stop_restore()
    test_strategy_sentinel_rules()
    test_reconciler_balance_uses_binance_ledger()
    test_agent_views()
    test_ceo_brief()
    test_telegram_commands()
    test_tp_restore_on_adopted_short()
    test_ledger_round_trips()
    test_reason_attribution()
    test_guardian_rules()
    test_halt_file_drives_scanner_gate()
    test_symbol_repeat_block()
    test_reconciler_checks()
    test_execution_quality_from_log()
    test_execq_acknowledge()
    test_edge_auditor_verdicts()
    print("test_desk_agents: ALL OK")
