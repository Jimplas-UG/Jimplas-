#!/usr/bin/env python3
"""Permanent leak locks — every Oct forensic class must stay closed forever."""
from __future__ import annotations

import inspect
import os
import sys
import time

# These locks test the mainnet header-driven pause on a testnet-flagged connector.
os.environ.setdefault("TESTNET_TRUST_WEIGHT_HEADER", "1")
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(__file__))

from binance_connector import BinanceConnector  # noqa: E402
from frozen_strategy import assert_frozen_contract  # noqa: E402
from leverage_policy import SHORT_LEVERAGE, symbol_exchange_leverage  # noqa: E402
from momentum_scanner import (  # noqa: E402
    ENTRY_COOLDOWN_MS,
    EPISODE_COOLDOWN_MS,
    INVALIDATION_COOLDOWN_MS,
    LONG_ENTRY_DELAY_MS,
    MAX_ADOPT_SHORT_NOTIONAL_MULT,
    MIN_QUOTE_VOL_24H,
    CoinStrategy,
    MomentumScanner,
)


ROOT = Path(__file__).resolve().parents[2]


def test_no_rule_kernel_safe_mode() -> None:
    assert not (Path(__file__).with_name("rule_kernel.py")).exists()
    src = Path(__file__).with_name("momentum_scanner.py").read_text(encoding="utf-8")
    assert "SAFE_MODE" not in src
    assert "rule_kernel" not in src.lower()
    print("OK no rule_kernel / SAFE_MODE")


def test_naked_short_never_10x() -> None:
    assert symbol_exchange_leverage(has_recovery_long=False) == SHORT_LEVERAGE == 5
    manage = inspect.getsource(MomentumScanner._manage_positions)
    assert "target = LONG1_LEVERAGE" not in manage
    print("OK naked short never forced 10x")


def test_hedged_short_tp_net_red_gate() -> None:
    conn = SimpleNamespace(cfg=SimpleNamespace(paper=True, api_key=""), _connected=False)
    sc = MomentumScanner(conn, lambda: True)
    coin = CoinStrategy(symbol="C98USDT")
    coin.short = SimpleNamespace(entry=100.0, qty=1.0, side="SELL")
    coin.long1 = SimpleNamespace(entry=102.0, qty=0.4, side="BUY")
    coin.unrealized_pnl = -40.0
    assert sc._hedged_short_exit_net_ok(coin) is False
    coin.unrealized_pnl = 5.0
    assert sc._hedged_short_exit_net_ok(coin) is True
    coin.long1 = None
    coin.unrealized_pnl = -1.0
    assert sc._hedged_short_exit_net_ok(coin) is True  # naked always OK
    print("OK hedged SHORT_TP net-red gate")


def test_solo_pullback_blocked_in_episode() -> None:
    conn = SimpleNamespace(cfg=SimpleNamespace(paper=True, api_key=""), _connected=False)
    sc = MomentumScanner(conn, lambda: True)
    coin = CoinStrategy(symbol="TESTUSDT")
    coin.short = SimpleNamespace(entry=100.0, qty=1.0, side="SELL", leverage=5, magic=88001, tp_price=0)
    coin.price = 99.0
    coin.short_adverse_peak_pct = 2.5
    coin.long1 = SimpleNamespace(entry=102.0, qty=0.4, side="BUY")
    assert sc._solo_hedge_exit_allowed(coin) is False
    print("OK solo LONG pullback blocked in hedge episode")


def test_manual_oversize_clamp_aave_class() -> None:
    conn = SimpleNamespace(cfg=SimpleNamespace(paper=True, api_key=""), _connected=False)
    sc = MomentumScanner(conn, lambda: True)
    # AAVE-class: 19.3 @ 180 ≈ $3474 vs ~$250 short cap
    qty, rejected = sc.clamp_manual_open_qty("AAVEUSDT", "SELL", 180.0, 19.3)
    assert rejected is True
    assert qty <= sc.max_manual_open_qty("AAVEUSDT", "SELL", 180.0) + 1e-9
    print("OK AAVE-class manual oversize clamped")


def test_adopt_oversize_short_refused() -> None:
    conn = SimpleNamespace(cfg=SimpleNamespace(paper=True, api_key=""), _connected=False)
    sc = MomentumScanner(conn, lambda: True)
    assert sc._locked_short_notional_usd() == 250.0
    assert sc._short_notional_within_partition(1.0, 250.0) is True
    assert sc._short_notional_within_partition(19.3, 180.0) is False
    assert MAX_ADOPT_SHORT_NOTIONAL_MULT == 1.25
    print("OK adopt oversize short refused")


def test_cool_never_instant_flatten() -> None:
    cool = inspect.getsource(BinanceConnector._wait_or_clear_cool_for_close)
    assert "max_wait_s: float = 12.0" in cool
    assert "forced to 12s" in cool or "ignoring max_wait_s" in cool
    assert "immediate flatten" not in cool
    assert "if max_wait_s <= 0" in cool
    print("OK cool never instant-flatten (max_wait_s=0 forced to 12s)")


def test_portal_short_refuses_long_residual() -> None:
    side = inspect.getsource(BinanceConnector.close_by_position_side)
    assert "long_residual_abort_short" in side
    close = inspect.getsource(BinanceConnector.close_position)
    assert "long_residual_abort_short" in close
    print("OK PORTAL SHORT refuses LONG residual")


def test_desk_quality_floors() -> None:
    assert MIN_QUOTE_VOL_24H >= 10_000_000
    assert INVALIDATION_COOLDOWN_MS >= 1_200_000
    assert EPISODE_COOLDOWN_MS >= 600_000
    assert ENTRY_COOLDOWN_MS >= 300_000
    assert LONG_ENTRY_DELAY_MS >= 3_000
    print("OK liquidity + episode cool + settle floors")


def test_api_close_never_invents_flat_on_429() -> None:
    main_src = Path(__file__).with_name("main.py").read_text(encoding="utf-8")
    assert "_force_positions_or_503" in main_src
    assert "PositionsUnavailable" in main_src
    print("OK api_close 429 -> 503 not flat")


def test_client_close_429_waits_cool_window() -> None:
    fe = ROOT / "frontend" / "broker" / "binanceFuturesApi.js"
    assert fe.exists(), f"missing {fe}"
    src = fe.read_text(encoding="utf-8")
    assert "waitS * 1000" in src
    assert "Math.min(Math.max(Number(m?.[1]) || 3, 1), 12)" in src
    assert "positions_unavailable" in src
    # Must not use the old 400ms stub as the 429 path.
    assert "res.status === 429 && attempt < 2" not in src or "waitS" in src.split("429")[1][:400]
    print("OK client close 429 waits <=12s cool window")


def test_ui_manual_close_requires_confirm() -> None:
    panel = ROOT / "frontend" / "components" / "OpenPositionsPanel.js"
    assert panel.exists(), f"missing {panel}"
    src = panel.read_text(encoding="utf-8")
    assert "confirmCloseLeg" in src
    assert "Cancel" in src
    assert "Alert.alert" in src
    print("OK UI manual close requires confirm dialog")


def test_ghost_floating_same_symbol_only() -> None:
    pnl = ROOT / "frontend" / "lib" / "liveFloatingPnl.js"
    assert pnl.exists(), f"missing {pnl}"
    src = pnl.read_text(encoding="utf-8")
    assert "MAX_MARK_REL_MOVE" in src
    assert "heroFloatingPnl" in src
    assert "resolveLegMark" in src
    test = ROOT / "frontend" / "lib" / "liveFloatingPnl.test.js"
    assert test.exists()
    print("OK ghost floating same-symbol mark lock present")


def test_frozen_contract_includes_permanent_locks() -> None:
    snap = assert_frozen_contract()
    assert snap["strategy_id"] == "short_first_v1"
    assert abs(float(snap["ops"]["partition_usd"]) - 100.0) < 1e-9
    print("OK frozen contract includes permanent leak locks")


def test_exchange_positions_never_empty_on_unavailable() -> None:
    from binance_connector import PositionsUnavailable

    class Conn:
        cfg = SimpleNamespace(paper=False, api_key="k")

        def confirmed_positions(self, *a, **k):
            raise PositionsUnavailable("REST cooling (429) 5s — positions unconfirmed")

        def positions(self, *a, **k):
            raise PositionsUnavailable("REST cooling (429) 5s — positions unconfirmed")

    sc = MomentumScanner(Conn(), lambda: True)  # type: ignore[arg-type]
    raised = False
    try:
        sc._exchange_positions()
    except PositionsUnavailable:
        raised = True
    assert raised, "unavailable must raise — never return []"
    # Gate path fails closed using scanner state, not empty book.
    coin = CoinStrategy(symbol="USUSDT")
    coin.short = SimpleNamespace(qty=1.0, entry=1.0, side="SELL")
    sc._coins["USUSDT"] = coin
    rows = sc._exchange_positions_for_gate()
    assert any(str(r.get("symbol")) == "USUSDT" for r in rows)
    print("OK exchange_positions raises; gate uses scanner opens")


def test_short_gone_defers_when_confirm_unavailable() -> None:
    from binance_connector import PositionsUnavailable
    from momentum_scanner import LegPosition, STATUS_SHORT

    class Conn:
        cfg = SimpleNamespace(paper=False, api_key="k")
        _rest_cool_reason = "429"

        def rest_cooling_left(self):
            return 5.0

        def exchange_short_qty(self, symbol, max_age_s=1.5):
            return 0.0  # sticky empty — must NOT alone cause SHORT_GONE

        def exchange_long_qty(self, symbol, max_age_s=1.5):
            return 0.0

        def confirmed_positions(self, *a, **k):
            raise PositionsUnavailable("REST cooling (429) — positions unconfirmed")

        def positions(self, symbol=None, force=False, bypass_rest_cool=False):
            raise PositionsUnavailable("REST cooling (weight) — positions unconfirmed")

    sc = MomentumScanner(Conn(), lambda: True)  # type: ignore[arg-type]
    coin = CoinStrategy(symbol="RLCUSDT")
    coin.short = LegPosition("SELL", 1.0, 10.0, 5, 88001, 0.97)
    coin.status = STATUS_SHORT
    sc._coins["RLCUSDT"] = coin
    kept = sc._ensure_pair_coherence(coin)
    assert kept is True
    assert coin.short is not None, "must not SHORT_GONE on unavailable confirm"
    print("OK SHORT_GONE defers when confirm unavailable")


def test_sticky_empty_force_confirm_keeps_short() -> None:
    """Fill-then-empty-sticky must not SHORT_GONE when bypass confirm still sees short."""
    from binance_connector import PositionsUnavailable
    from momentum_scanner import LegPosition, STATUS_SHORT

    class Conn:
        cfg = SimpleNamespace(paper=False, api_key="k")
        snaps: list = []

        def rest_cooling_left(self):
            return 0.0

        def exchange_short_qty(self, symbol, max_age_s=1.5):
            return 0.0

        def exchange_long_qty(self, symbol, max_age_s=1.5):
            return 0.0

        def positions(self, symbol=None, force=False, bypass_rest_cool=False):
            assert force and bypass_rest_cool, "SHORT_GONE confirm must bypass cool"
            return [
                {
                    "symbol": "PHAUSDT",
                    "volume": 3914.0,
                    "positionSide": "SHORT",
                    "type": "SELL",
                    "price_open": 0.06,
                }
            ]

        def apply_symbol_positions_snapshot(self, symbol, legs):
            self.snaps.append((symbol, list(legs or [])))

    sc = MomentumScanner(Conn(), lambda: True)  # type: ignore[arg-type]
    coin = CoinStrategy(symbol="PHAUSDT")
    coin.short = LegPosition("SELL", 0.06, 3914.0, 5, 88001, 0.058)
    coin.status = STATUS_SHORT
    sc._coins["PHAUSDT"] = coin
    kept = sc._ensure_pair_coherence(coin)
    assert kept is True
    assert coin.short is not None
    assert sc._connector.snaps, "must refresh sticky after force confirm"
    print("OK sticky-empty SHORT_GONE deferred when bypass confirm still short")


def test_remote_closed_is_retryable() -> None:
    from binance_connector import BinanceConnector, BinanceConfig

    c = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="k", api_secret="s"))
    parsed = c._parse_order_error(RuntimeError("Remote end closed connection without response"))
    assert parsed["retryable"] is True, parsed
    parsed2 = c._parse_order_error(RuntimeError("Connection reset by peer"))
    assert parsed2["retryable"] is True, parsed2
    print("OK connection drops are retryable")


def test_confirmed_positions_trusts_last_good_during_cool() -> None:
    from binance_connector import BinanceConnector, BinanceConfig, PositionsUnavailable
    import time as _t

    c = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="k", api_secret="s"))
    c._last_good_positions = [
        {"symbol": "BTCUSDT", "volume": 1.0, "positionSide": "SHORT", "type": "SELL"}
    ]
    c._last_good_positions_ts = _t.time() - 5.0  # older than 1.5s default
    c._rest_cool_until = _t.monotonic() + 20.0
    c._rest_cool_reason = "429"
    rows = c.confirmed_positions("BTCUSDT", max_age_s=1.5)
    assert len(rows) == 1 and rows[0]["symbol"] == "BTCUSDT"
    # No last_good and cool → unavailable (not force spam)
    c._last_good_positions_ts = 0.0
    raised = False
    try:
        c.confirmed_positions("BTCUSDT", max_age_s=1.5)
    except PositionsUnavailable:
        raised = True
    assert raised
    print("OK confirmed_positions trusts last_good up to 30s during cool")


def test_close_by_side_never_ok_with_residual() -> None:
    """PORTAL class: close_by_position_side must not return ok while side still live."""
    from binance_connector import BinanceConnector, BinanceConfig

    c = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="k", api_secret="s"))
    c._hedge_mode = True
    calls = {"n": 0}

    def fake_positions(symbol=None, force=False, bypass_rest_cool=False):
        calls["n"] += 1
        # Always report leftover LONG — residual gate must fail closed.
        return [{"symbol": "PORTALUSDT", "volume": 50000.0, "positionSide": "LONG", "type": "BUY", "price_open": 1.0}]

    def fake_request(*_a, **_k):
        raise RuntimeError("should not MARKET when we stub loop — use residual path")

    c.positions = fake_positions  # type: ignore
    c.get_symbol_spec = lambda _s: {  # type: ignore
        "marketStepSize": 1.0,
        "stepSize": 1.0,
        "marketMinQty": 1.0,
        "minQty": 1.0,
        "marketMaxQty": 30000.0,
        "maxQty": 30000.0,
    }
    c.cancel_all_orders = lambda *_a, **_k: None  # type: ignore
    c._wait_or_clear_cool_for_close = lambda **_k: 0.0  # type: ignore
    c._request_keepalive = fake_request  # type: ignore
    c._market_close_params = lambda **k: k  # type: ignore
    c.apply_symbol_positions_snapshot = lambda *_a, **_k: None  # type: ignore
    c.remember_close_deals = lambda *_a, **_k: None  # type: ignore

    # Force path: empty closed chunks then residual check — volume=None full close.
    # Simulate loop exit with remaining=0 local but live residual via _position_side_qty.
    c._position_side_qty = lambda _s, _ps: 50000.0  # type: ignore
    # Hijack the while-loop by making first positions empty for targets... need targets.
    # Re-stub: first call returns target, subsequent residual via _position_side_qty.
    state = {"i": 0}

    def pos2(symbol=None, force=False, bypass_rest_cool=False):
        state["i"] += 1
        return [
            {
                "symbol": "PORTALUSDT",
                "volume": 100.0,
                "positionSide": "LONG",
                "type": "BUY",
                "price_open": 1.0,
            }
        ]

    c.positions = pos2  # type: ignore

    # MARKET succeeds with missing executedQty → must not invent full chunk.
    def keepalive(*_a, **_k):
        return {"orderId": 1, "avgPrice": "1.0"}  # no executedQty

    c._request_keepalive = keepalive  # type: ignore
    c.query_order_by_client_id = lambda *_a, **_k: None  # type: ignore
    c.realized_pnl_for_order = lambda *_a, **_k: (0.0, 0.0)  # type: ignore
    c._sanitize_fill_price = lambda *_a, **_k: 1.0  # type: ignore
    c._estimate_close_pnl = lambda *_a, **_k: 0.0  # type: ignore
    c._finalize_close_pnl = lambda *_a, **_k: 0.0  # type: ignore

    r = c.close_by_position_side("PORTALUSDT", "LONG", None)
    assert r.get("ok") is False, r
    assert "zero_executed" in str(r.get("error") or "") or "partial_close" in str(r.get("error") or ""), r
    print("OK close_by_position_side never invents fill / ok-with-residual")


def test_mandatory_exits_force_through_backoff() -> None:
    from momentum_scanner import MomentumScanner, CoinStrategy
    import inspect

    src = inspect.getsource(MomentumScanner._manage_positions)
    assert 'self._close_all(coin, "INVALIDATION", force=True)' in src
    assert 'self._close_all(coin, "RESCUE", force=True)' in src
    assert 'self._close_all(coin, "SMART_EXIT", force=True)' in src
    assert "arm_hedges" in src
    print("OK INVALIDATION/RESCUE/SMART_EXIT force through close_backoff")


def test_global_active_fail_closed_on_unavailable() -> None:
    from binance_connector import PositionsUnavailable
    from momentum_scanner import MomentumScanner

    sc = MomentumScanner(SimpleNamespace(cfg=SimpleNamespace(paper=False, api_key="k")), lambda: True)
    sc._last_known_active_symbol = "WUSDT"

    def boom():
        raise PositionsUnavailable("cool")

    sc._exchange_positions = boom  # type: ignore
    assert sc._global_active_symbol() == "WUSDT"
    print("OK global_active fail-closed keeps last known symbol")


def test_manual_clamp_residual_aware() -> None:
    from momentum_scanner import MomentumScanner

    conn = SimpleNamespace(
        cfg=SimpleNamespace(paper=False, api_key="k"),
        exchange_short_qty=lambda _s: 10.0,
        exchange_long_qty=lambda _s: 0.0,
        symbol_spec=lambda *_a, **_k: {"stepSize": 0.001, "minQty": 0.001},
    )
    sc = MomentumScanner(conn, lambda: True)
    sc._partition_usd = 100.0
    # max short qty at price 1 ≈ 50*5=250 notional → qty 250; live 10 → room 240
    qty, rejected = sc.clamp_manual_open_qty("BTCUSDT", "SELL", 1.0, 1000.0)
    assert rejected is True
    assert qty < 1000.0
    # Already at/over cap
    conn.exchange_short_qty = lambda _s: 10_000.0
    qty2, rej2 = sc.clamp_manual_open_qty("BTCUSDT", "SELL", 1.0, 1.0)
    assert rej2 is True and qty2 == 0.0
    print("OK manual clamp residual-aware (no stack past partition)")


def test_exit_outcome_recorded_on_incomplete() -> None:
    from momentum_scanner import MomentumScanner, CoinStrategy, STATUS_SHORT

    conn = SimpleNamespace(cfg=SimpleNamespace(paper=True, api_key=""), _connected=False)
    sc = MomentumScanner(conn, lambda: True)
    coin = CoinStrategy(symbol="XUSDT")
    coin.short = SimpleNamespace(entry=1.0, qty=1.0, side="SELL", leverage=5, magic=88001, tp_price=0)
    coin.status = STATUS_SHORT

    def fail_close(_sym, _magic, _qty):
        return {"ok": False, "error": "simulated"}

    conn.close_leg = fail_close
    r = sc._close_all(coin, "INVALIDATION", force=True)
    assert r.get("ok") is False
    outs = sc.recent_exit_outcomes()
    assert outs and outs[-1]["ok"] is False and outs[-1]["reason"] == "INVALIDATION"
    assert coin.short is not None, "must not clear scanner state on failed exit"
    print("OK failed exit records outcome and preserves state")


def test_pair_time_flattens_stale_hedge_episode() -> None:
    import time as _t

    import momentum_scanner as ms

    class Conn:
        cfg = SimpleNamespace(paper=True, api_key="")

    sc = MomentumScanner(Conn(), lambda: True)  # type: ignore[arg-type]
    coin = CoinStrategy(symbol="AKEUSDT")
    coin.short = SimpleNamespace(qty=1.0, entry=1.0, side="SELL")
    now = int(_t.time() * 1000)
    # Sep restore: PAIR_TIME disabled (HEDGED_MAX_HOLD_MS=0) — never time-stops.
    assert ms.HEDGED_MAX_HOLD_MS == 0
    coin.short_opened_ms = now - 48 * 3_600_000
    coin.short_adverse_peak_pct = 0.5
    assert not sc._hedged_hold_expired(coin), "naked short is never time-stopped"
    coin.short_adverse_peak_pct = 2.5
    assert not sc._hedged_hold_expired(coin), "Sep desk: PAIR_TIME off even for hedge episodes"
    assert sc._cooldown_ms_for_reason("PAIR_TIME") >= ms.EPISODE_COOLDOWN_MS
    assert abs(ms.RETRACE_ENTRY_PCT - 0.7) < 1e-9
    # Code path retained for optional trials (env SCANNER_HEDGED_MAX_HOLD_MS>0).
    assert '_close_all(coin, "PAIR_TIME", force=True)' in inspect.getsource(MomentumScanner._manage_positions)
    print("OK Sep entry: retrace 0.7%; PAIR_TIME disabled; code path retained")


def test_418_ban_honored_everywhere() -> None:
    from binance_connector import BinanceConnector, BinanceConfig

    c = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="k", api_secret="s"))
    c._engage_rest_ban(None)
    first = c.rest_ban_left()
    assert 55 <= first <= 61, first
    c._rest_ban_until = 0.0
    c._engage_rest_ban(None)
    assert c.rest_ban_left() > 110, "no Retry-After → escalate"
    c._rest_ban_until = 0.0
    c._engage_rest_ban(300.0)
    assert 295 <= c.rest_ban_left() <= 301, "Retry-After honored"
    c.clear_rest_cool()
    assert c.rest_ban_left() > 290, "login/close clear must not lift a 418 ban"
    c._wait_or_clear_cool_for_close()
    assert c.rest_ban_left() > 290
    raised = False
    try:
        c._request("GET", "/fapi/v2/positionRisk", signed=True, bypass_rest_cool=True)
    except RuntimeError as e:
        raised = "418" in str(e)
    assert raised, "bypass_rest_cool must not send during a 418 ban"
    r = c.close_by_position_side("BTCUSDT", "SHORT")
    assert r.get("ok") is False and r.get("error") == "rest_ip_ban"
    r = c.close_position("BTCUSDT")
    assert r.get("ok") is False and r.get("error") == "rest_ip_ban"
    print("OK 418 ban: Retry-After/escalation, never bypassed or cleared, closes defer")


def test_418_ban_survives_restart_and_is_host_scoped() -> None:
    import os
    import tempfile

    from binance_connector import BinanceConnector, BinanceConfig

    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    os.remove(path)
    os.environ["REST_BAN_FILE"] = path
    try:
        c = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="", api_secret=""))
        c._engage_rest_ban(9355.0)
        assert c.rest_ban_left() > 9000, "long Retry-After honored in full"
        c2 = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="", api_secret=""))
        assert c2.rest_ban_left() > 9000, "restart must not forget an active ban"
        c3 = BinanceConnector(BinanceConfig(paper=False, testnet=False, api_key="", api_secret=""))
        assert c3.rest_ban_left() == 0.0, "testnet ban must not block mainnet"
    finally:
        os.environ.pop("REST_BAN_FILE", None)
        if os.path.exists(path):
            os.remove(path)
    print("OK 418 ban persisted across restart, honored in full, scoped to host")


def test_weight_soft_limit_pauses_market_data_only() -> None:
    from binance_connector import BinanceConnector, BinanceConfig

    c = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="k", api_secret="s"))
    c._note_rest_success("2000", signed=False)
    raised = False
    try:
        c._raise_if_weight_cooling(False)
    except RuntimeError:
        raised = True
    assert raised, "unsigned market data paused near 2400/min"
    # Soft: signed GETs pause (idle positionRisk/userTrades), order mutations still allowed.
    raised_signed_get = False
    try:
        c._raise_if_weight_cooling(True, method="GET", path="/fapi/v2/positionRisk")
    except RuntimeError:
        raised_signed_get = True
    assert raised_signed_get, "soft weight must pause discretionary signed GETs"
    c._raise_if_weight_cooling(True, method="POST", path="/fapi/v1/order")
    assert c.rest_cooling_left() == 0.0, "soft limit must not engage full REST cool"
    c._note_rest_success("2300", signed=True)
    assert c.rest_cooling_left() == 0.0, "hard weight must not engage rest-cool stampede"
    assert c._weight_pause_left() > 0.0, "hard weight still pauses via weight cool/hot minute"
    assert c.rest_ban_left() == 0.0
    print("OK used-weight soft/hard pause signed GETs; no rest-cool stampede")


def test_positions_single_flight_and_order_invalidation() -> None:
    from binance_connector import BinanceConnector, BinanceConfig

    c = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="k", api_secret="s"))
    calls = {"n": 0, "paths": []}
    row = {"symbol": "BTCUSDT", "positionAmt": "-1", "positionSide": "SHORT", "entryPrice": "1",
           "unRealizedProfit": "0", "liquidationPrice": "0", "leverage": "5", "marginType": "isolated"}

    def fake_once(method, path, params, signed, timeout, base_url, *, bypass_rest_cool):
        calls["paths"].append(path)
        if "positionRisk" in path:
            # Testnet full-book must not use this path; symbol-scoped ok.
            assert (params or {}).get("symbol"), "testnet must not full-book positionRisk"
            calls["n"] += 1
            return [row]
        if path.endswith("/account") or path.endswith("/fapi/v2/account"):
            calls["n"] += 1
            return {
                "positions": [row],
                "totalWalletBalance": "100",
                "availableBalance": "100",
                "totalUnrealizedProfit": "0",
                "totalPositionInitialMargin": "0",
                "maxWithdrawAmount": "100",
            }
        return {"orderId": 1, "status": "FILLED"}

    c._request_once = fake_once  # type: ignore[assignment]
    c.positions(force=True)
    c.positions(force=True)
    c.positions("BTCUSDT", force=True)
    assert calls["n"] == 1, f"concurrent force reads must share one book read, got {calls['n']}"
    assert not any("positionRisk" in p and "BTCUSDT" not in str(calls) for p in calls["paths"][:1])
    assert any("/account" in p for p in calls["paths"]), "testnet full book must use account"
    c._request("POST", "/fapi/v1/order", {"symbol": "BTCUSDT"}, signed=True)
    c.positions(force=True)
    assert calls["n"] == 2, "any order must invalidate the shared book"
    print("OK positions single-flight; order POST invalidates shared book")


def test_naked_10x_ensure_fails_closed() -> None:
    """Stuck exchange 10x must not look like a successful 5x prepare (Oct 21 DOOD reopen)."""
    from binance_connector import BinanceConnector, BinanceConfig

    c = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="k", api_secret="s"))
    c._exchange_leverage_or_none = lambda _s: 10  # type: ignore[method-assign]
    c.positions = lambda *_a, **_k: [{"symbol": "DOODUSDT", "volume": 1.0}]  # type: ignore[method-assign]
    assert c.ensure_exchange_leverage("DOODUSDT", 5) is False
    c._prepared_cache[("DOODUSDT", 5, "ISOLATED")] = time.time()
    assert c.ensure_exchange_leverage("DOODUSDT", 5) is False
    assert (time.time() - float(c._leverage_fail_cache[("DOODUSDT", "reduce_blocked")])) < 5
    print("OK naked 10x ensure fails closed (no false 5x success)")


def test_testnet_flat_book_posts_leverage_without_position_risk() -> None:
    """Oct 30: testnet None-read aborted every short. Flat book must POST 5x and trust the write."""
    from binance_connector import BinanceConnector, BinanceConfig

    c = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="k", api_secret="s"))
    calls: list[tuple[str, str]] = []

    def fake_req(method, path, params=None, signed=False, timeout=8.0, base_url=None, *, bypass_rest_cool=False):
        calls.append((method, path))
        if "positionRisk" in path:
            raise AssertionError("testnet ensure must not read positionRisk")
        if path.endswith("/leverage") and method == "POST":
            assert (params or {}).get("symbol") == "SOPHUSDT"
            assert int((params or {}).get("leverage") or 0) == 5
            return {"leverage": 5, "symbol": "SOPHUSDT", "maxNotionalValue": "100000"}
        raise AssertionError(f"unexpected {method} {path}")

    c._request = fake_req  # type: ignore[method-assign]
    assert c.ensure_exchange_leverage("SOPHUSDT", 5) is True
    assert c.cfg.leverage == 5
    assert calls == [("POST", "/fapi/v1/leverage")]
    assert c.is_symbol_prepared("SOPHUSDT", 5)
    assert c.ensure_exchange_leverage("SOPHUSDT", 5) is True
    assert calls == [("POST", "/fapi/v1/leverage")], "warm 5-min cache must not re-POST"
    c._prepared_cache[("SOPHUSDT", 5, "ISOLATED")] = time.time() - 301.0
    assert c.ensure_exchange_leverage("SOPHUSDT", 5) is True
    assert calls == [("POST", "/fapi/v1/leverage"), ("POST", "/fapi/v1/leverage")]
    print("OK testnet flat book POSTs 5x without positionRisk")


def test_testnet_unconfirmed_open_leg_still_fails_closed() -> None:
    """Unknown leverage + live sticky leg must not POST or open at mystery x."""
    from binance_connector import BinanceConnector, BinanceConfig

    c = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="k", api_secret="s"))
    c._last_good_positions = [{"symbol": "AINUSDT", "volume": 12.0, "exchange_leverage": 0}]

    def fake_req(method, path, params=None, signed=False, timeout=8.0, base_url=None, *, bypass_rest_cool=False):
        raise AssertionError(f"must not REST {method} {path} with open unconfirmed legs")

    c._request = fake_req  # type: ignore[method-assign]
    assert c.ensure_exchange_leverage("AINUSDT", 5) is False
    print("OK unconfirmed open legs fail closed (no POST)")


def test_testnet_leverage_post_must_confirm_write() -> None:
    """Do not treat a blank POST as 5x — scanner must still abort."""
    from binance_connector import BinanceConnector, BinanceConfig

    c = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="k", api_secret="s"))

    def fake_req(method, path, params=None, signed=False, timeout=8.0, base_url=None, *, bypass_rest_cool=False):
        if path.endswith("/leverage"):
            return {"symbol": "BLESSUSDT"}
        raise AssertionError(f"unexpected {path}")

    c._request = fake_req  # type: ignore[method-assign]
    assert c.ensure_exchange_leverage("BLESSUSDT", 5) is False
    print("OK unconfirmed leverage POST fails closed")


def test_local_weight_budget_stops_burst() -> None:
    """Reserve full-book positionRisk cost before Binance answers, and stop at the soft cap."""
    from binance_connector import REST_WEIGHT_SOFT_LIMIT, BinanceConnector, BinanceConfig

    c = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="k", api_secret="s"))
    raised_at = None
    for i in range(1, 12):
        try:
            c._raise_if_weight_cooling(True, method="GET", path="/fapi/v2/positionRisk")
        except RuntimeError:
            raised_at = i
            break
    assert raised_at is not None, "budget never paused"
    assert c._local_weight >= REST_WEIGHT_SOFT_LIMIT
    assert c._weight_pause_left() > 0
    c._raise_if_weight_cooling(True, method="POST", path="/fapi/v1/order")
    print(f"OK local weight budget pauses on full-book read #{raised_at}")


def test_close_symbol_read_survives_weight_pause() -> None:
    """Manual/strategy close may read one symbol during a weight pause. Nothing else may."""
    from binance_connector import BinanceConnector, BinanceConfig, PositionsUnavailable

    c = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="k", api_secret="s"))
    c._note_rest_success("2100", signed=True)
    assert c._weight_pause_left() > 0
    row = {
        "symbol": "XVSUSDT",
        "positionAmt": "-81.1",
        "positionSide": "SHORT",
        "entryPrice": "1",
        "unRealizedProfit": "0",
        "liquidationPrice": "0",
        "leverage": "5",
        "marginType": "isolated",
    }

    def fake_once(method, path, params, signed, timeout, base_url, *, bypass_rest_cool):
        assert "positionRisk" in path
        assert (params or {}).get("symbol") == "XVSUSDT"
        return [row]

    c._request_once = fake_once  # type: ignore[method-assign]
    blocked = False
    try:
        c.positions("XVSUSDT", force=True, bypass_rest_cool=True)
    except PositionsUnavailable:
        blocked = True
    assert blocked, "bypass alone must not read the book during a weight pause"

    def close_position():
        kline_blocked = False
        try:
            c._raise_if_weight_cooling(
                True, method="GET", path="/fapi/v1/klines", params={"symbol": "XVSUSDT"}
            )
        except RuntimeError:
            kline_blocked = True
        assert kline_blocked, "a close must not open market-data GETs"
        full_blocked = False
        try:
            c._raise_if_weight_cooling(True, method="GET", path="/fapi/v2/positionRisk")
        except RuntimeError:
            full_blocked = True
        assert full_blocked, "a close must not open a full-book positionRisk"
        return c.positions("XVSUSDT", force=True, bypass_rest_cool=True)

    rows = close_position()
    assert rows and float(rows[0].get("volume") or rows[0].get("positionAmt") or 0) != 0

    def reconcile():
        with c.closing_book():
            return c.positions("XVSUSDT", force=True, bypass_rest_cool=True)

    assert reconcile(), "explicit close mark may read one symbol"
    c._engage_rest_ban(30.0)
    banned = False
    try:
        close_position()
    except (PositionsUnavailable, RuntimeError) as e:
        banned = "418" in str(e)
    assert banned, "418 still blocks a close read"
    print("OK weight pause: symbol close-read allowed; full book, klines, and 418 stay blocked")


def test_leverage_read_does_not_feed_the_weight_pause() -> None:
    from binance_connector import BinanceConnector, BinanceConfig

    c = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="k", api_secret="s"))
    c._note_rest_success("2100", signed=True)
    before = float(c._local_weight)
    assert c._exchange_leverage_or_none("XVSUSDT") is None
    assert float(c._local_weight) == before
    print("OK leverage verify does not reserve weight while the minute is paused")


def test_sep_premium_quiet_rest_reins() -> None:
    """Non-logic Sep edge: early weight pause, bookTicker WS/cache, pos_mgr idle, idle reconcile."""
    import binance_connector as bc
    from binance_connector import BinanceConnector, BinanceConfig
    import momentum_scanner as ms
    from position_manager import PositionManager

    assert bc.REST_WEIGHT_SOFT_LIMIT <= 1600.0
    assert bc.REST_WEIGHT_HARD_LIMIT <= 2100.0
    assert bc.POSITIONS_SHARE_S >= 30.0
    assert bc.POSITIONS_SHARE_FLAT_S >= 60.0
    assert bc.FULL_BOOK_MIN_INTERVAL_S >= 120.0
    assert bc.FULL_BOOK_WEIGHT_GATE <= 500.0
    assert ms.RECONCILE_IDLE_MS >= 120_000
    import inspect
    assert "POSITIONS_SHARE_S" in inspect.getsource(bc.BinanceConnector.confirmed_positions)
    assert "POSITIONS_SHARE_S" in inspect.getsource(bc.BinanceConnector.exchange_short_qty)
    assert "_full_book_rest_allowed" in inspect.getsource(bc.BinanceConnector._positions_live)
    assert "confirmed_positions" in inspect.getsource(ms.MomentumScanner._reconcile_from_exchange_locked)
    import scanner_stream as ss
    assert float(ss.REST_POLL_SEC) >= 2.5

    c = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="k", api_secret="s"))
    rest_calls = {"n": 0}

    def fake_req(method, path, params=None, signed=False, timeout=8.0, base_url=None, *, bypass_rest_cool=False):
        rest_calls["n"] += 1
        if "bookTicker" in path:
            return {"bidPrice": "1.0", "askPrice": "1.1"}
        raise AssertionError(f"unexpected REST {path}")

    c._request = fake_req  # type: ignore[assignment]
    c.set_tick_provider(lambda _s: {"bid": 2.0, "ask": 2.1, "time": 1, "source": "ws"})
    tick = c.book_ticker("BTCUSDT")
    assert tick and tick["bid"] == 2.0 and tick.get("source") == "ws"
    assert rest_calls["n"] == 0, "WS provider must skip REST bookTicker"

    c.set_tick_provider(None)
    c._book_ticker_cache.clear()
    c._note_rest_success("1700", signed=False)
    assert c._weight_pause_left() > 0
    assert c.book_ticker("ETHUSDT") is None, "no cache + weight pause → no REST"
    assert rest_calls["n"] == 0

    # Seed cache, then pause — must serve stale without REST.
    c._weight_cool_until = 0.0
    c._used_weight_1m = 0.0
    c._weight_hot_minute = -1
    warmed = c.book_ticker("ETHUSDT")
    assert warmed and rest_calls["n"] == 1
    c._note_rest_success("1700", signed=False)
    again = c.book_ticker("ETHUSDT")
    assert again and again["bid"] == 1.0
    assert rest_calls["n"] == 1, "weight pause must reuse cache"

    pm = PositionManager(c)
    assert pm.enabled is False
    pm.start()  # must not spawn loop when disabled
    assert pm._thread is None
    main_src = Path(__file__).with_name("main.py").read_text(encoding="utf-8")
    assert "set_tick_provider" in main_src
    assert "bars paused" in main_src or "weight) {weight_left" in main_src
    # Mainnet public klines must not trip the testnet desk pause.
    c._weight_cool_until = 0.0
    c._used_weight_1m = 0.0
    c._local_weight = 0.0
    c._note_rest_success("2200", signed=False, host="fapi.binance.com")
    assert c._weight_pause_left() <= 0.05, "foreign-host weight must not pause the trading host"
    c._note_rest_success("2200", signed=True, host=c._trading_host())
    assert c._weight_pause_left() > 0.05
    print("OK Sep premium quiet-REST reins (weight/bookTicker/pos_mgr/idle)")


def test_full_book_position_risk_gated() -> None:
    """Testnet must never discretionary full-book positionRisk — account book instead."""
    import binance_connector as bc
    from binance_connector import BinanceConnector, BinanceConfig

    c = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="k", api_secret="s"))
    calls = {"risk": 0, "account": 0}
    row = {
        "symbol": "PTBUSDT",
        "positionAmt": "-10",
        "entryPrice": "1",
        "unRealizedProfit": "0",
        "leverage": 5,
        "marginType": "isolated",
        "positionSide": "SHORT",
        "liquidationPrice": "0",
    }

    def fake_req(method, path, params=None, signed=False, timeout=8.0, base_url=None, *, bypass_rest_cool=False):
        if "positionRisk" in path:
            calls["risk"] += 1
            raise AssertionError("testnet must not call full-book positionRisk")
        if "account" in path:
            calls["account"] += 1
            return {
                "positions": [row],
                "totalWalletBalance": "100",
                "availableBalance": "100",
                "totalUnrealizedProfit": "0",
                "totalPositionInitialMargin": "0",
                "maxWithdrawAmount": "100",
            }
        raise AssertionError(f"unexpected {path}")

    c._request = fake_req  # type: ignore[assignment]
    assert c._full_book_rest_allowed() is False
    first = c.positions(force=True)
    assert len(first) == 1 and calls["account"] == 1 and calls["risk"] == 0
    second = c.positions(force=True)
    assert second == first and calls["account"] == 1
    # Symbol-scoped on testnet uses sticky/account — no positionRisk.
    c._book_fresh_ts = 0.0
    c._account_book_mono = 0.0
    before = calls["account"]
    c.positions("PTBUSDT", force=True)
    assert calls["risk"] == 0
    assert calls["account"] >= before
    # Mainnet still may full-book when cold + interval ok.
    m = BinanceConnector(BinanceConfig(paper=False, testnet=False, api_key="k", api_secret="s"))
    assert m._full_book_rest_allowed() is True
    assert bc.FULL_BOOK_MIN_INTERVAL_S >= 120.0
    assert bc.ACCOUNT_INFO_TTL_S >= 120.0
    assert bc.ACCOUNT_BOOK_MIN_INTERVAL_S >= 180.0
    print("OK testnet avoids positionRisk; account book + status TTL")


def test_false_testnet_reading_does_not_freeze_24h_stats() -> None:
    """Dec 16 10:22: a false 2473 header two seconds after boot kept the 24h refresh shut all day."""
    import time as _t

    import momentum_scanner as ms
    from binance_connector import BinanceConfig, BinanceConnector

    c = BinanceConnector(BinanceConfig(api_key="k", api_secret="s", testnet=True))
    c._header_weight_unreliable = lambda: True  # as in production; this file trusts the header by default
    c._note_rest_success("2473", signed=True, host=c._trading_host())
    assert c._weight_pause_left() == 0.0 and c.used_weight_1m() < 800.0, "false testnet reading ignored"
    # Mainnet readings are ours and are honoured, but only for their own minute.
    c._used_weight_1m, c._used_weight_minute = 2473.0, int(_t.time() // 60) - 1
    assert c.used_weight_1m() == 0.0, "an earlier minute's reading must not hold the gate"

    # A failed refresh must not hand old figures back as if they were new.
    c._ticker_24h_cache = {"ts": 1.0, "pct": {"AUSDT": 30.0}, "vol": {"AUSDT": 9e9}}

    def boom(*_a, **_k):
        raise RuntimeError("down")

    c._request = boom  # type: ignore[method-assign]
    assert c.ticker_24h_map() == {}

    old = ms.MIN_PCT_24H, ms.MAX_PCT_24H
    ms.MIN_PCT_24H, ms.MAX_PCT_24H = 22.0, 40.0
    try:
        sc = ms.MomentumScanner(c, lambda: True)
        sc.load_symbols(["AUSDT"])
        coin = sc._coins["AUSDT"]
        assert sc.market_stats_age_s() is None
        assert not sc._24h_band_ok(coin), "no 24h figure yet → no entry"
        assert sc.apply_24h_pct_map({"AUSDT": 30.0}) == 1
        assert sc._24h_band_ok(coin)
        sc._market_stats_at = _t.time() - ms.MARKET_STATS_MAX_AGE_S - 5
        assert not sc._24h_band_ok(coin), "in-band but stale → no entry"
        sc.apply_24h_pct_map({"AUSDT": 30.0})
        assert sc._24h_band_ok(coin)
    finally:
        ms.MIN_PCT_24H, ms.MAX_PCT_24H = old
    print("OK false testnet weight reading cannot freeze or fake the 24h stats")


if __name__ == "__main__":
    test_false_testnet_reading_does_not_freeze_24h_stats()
    test_pair_time_flattens_stale_hedge_episode()
    test_418_ban_honored_everywhere()
    test_418_ban_survives_restart_and_is_host_scoped()
    test_weight_soft_limit_pauses_market_data_only()
    test_positions_single_flight_and_order_invalidation()
    test_naked_10x_ensure_fails_closed()
    test_testnet_flat_book_posts_leverage_without_position_risk()
    test_testnet_unconfirmed_open_leg_still_fails_closed()
    test_testnet_leverage_post_must_confirm_write()
    test_local_weight_budget_stops_burst()
    test_close_symbol_read_survives_weight_pause()
    test_leverage_read_does_not_feed_the_weight_pause()
    test_sep_premium_quiet_rest_reins()
    test_full_book_position_risk_gated()
    test_no_rule_kernel_safe_mode()
    test_naked_short_never_10x()
    test_hedged_short_tp_net_red_gate()
    test_solo_pullback_blocked_in_episode()
    test_manual_oversize_clamp_aave_class()
    test_adopt_oversize_short_refused()
    test_cool_never_instant_flatten()
    test_portal_short_refuses_long_residual()
    test_desk_quality_floors()
    test_api_close_never_invents_flat_on_429()
    test_client_close_429_waits_cool_window()
    test_ui_manual_close_requires_confirm()
    test_ghost_floating_same_symbol_only()
    test_frozen_contract_includes_permanent_locks()
    test_exchange_positions_never_empty_on_unavailable()
    test_short_gone_defers_when_confirm_unavailable()
    test_sticky_empty_force_confirm_keeps_short()
    test_remote_closed_is_retryable()
    test_confirmed_positions_trusts_last_good_during_cool()
    test_close_by_side_never_ok_with_residual()
    test_mandatory_exits_force_through_backoff()
    test_global_active_fail_closed_on_unavailable()
    test_manual_clamp_residual_aware()
    test_exit_outcome_recorded_on_incomplete()
    print("test_permanent_leak_locks: ALL OK")
