"""
Dedicated Binance Futures execution engine — signal → validated → signed order.

Low-latency path: cached symbol filters, optional reference price (skip book ticker),
idempotent clientOrderId, structured error logs, timeout retry with exponential backoff.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from execution_guard import CircuitBreaker
from leverage_policy import apply_leverage_policy, exchange_leverage, required_leverage, sizing_leverage

log = logging.getLogger("execution_engine")

RETRY_BACKOFF_MS = (100, 200, 400)
# Longer than the 60s recvWindow, after which Binance refuses a stalled request.
UNKNOWN_HOLD_S = 90.0
MAX_RETRIES = 3
CLIENT_ID_PREFIX = "BSV32"


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _parse_binance_code(msg: str) -> int | None:
    m = re.search(r"(-?\d{4,5})", str(msg or ""))
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


@dataclass
class ExecutionSignal:
    symbol: str
    side: str
    quantity: float
    reference_price: float
    leverage: int = 5
    magic: int = 88001
    leg: str = "SHORT"
    sl: float | None = None
    tp: float | None = None
    signal_id: str = ""
    signal_ts_ms: int = 0
    margin_type: str = "ISOLATED"
    partition_usd: float = 0.0
    partition_pct: float = 0.0


@dataclass
class ExecutionResult:
    ok: bool
    symbol: str = ""
    side: str = ""
    quantity: float = 0.0
    fill_price: float = 0.0
    order_id: int | None = None
    client_order_id: str = ""
    latency_ms: float = 0.0
    signal_to_ack_ms: float | None = None
    error: str = ""
    http_code: int | None = None
    binance_code: int | None = None
    retry_count: int = 0
    retry_decision: str = "none"
    stage: str = "failed"
    tp_order_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "symbol": self.symbol,
            "side": self.side,
            "quantity": self.quantity,
            "fill_price": self.fill_price,
            "order_id": self.order_id,
            "client_order_id": self.client_order_id,
            "latency_ms": self.latency_ms,
            "signal_to_ack_ms": self.signal_to_ack_ms,
            "error": self.error or None,
            "http_code": self.http_code,
            "binance_code": self.binance_code,
            "retry_count": self.retry_count,
            "retry_decision": self.retry_decision,
            "stage": self.stage,
            "tp_order_id": self.tp_order_id,
        }


@dataclass
class ExecutionEvent:
    ts: int
    symbol: str
    side: str
    quantity: float
    stage: str
    leg: str = ""
    order_id: int | None = None
    client_order_id: str = ""
    fill_price: float | None = None
    latency_ms: float | None = None
    error: str | None = None
    tp: float | None = None
    sl: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "symbol": self.symbol,
            "coin": self.symbol.replace("USDT", ""),
            "side": self.side,
            "quantity": self.quantity,
            "stage": self.stage,
            "leg": self.leg,
            "order_id": self.order_id,
            "client_order_id": self.client_order_id,
            "fill_price": self.fill_price,
            "latency_ms": self.latency_ms,
            "error": self.error,
            "tp": self.tp,
            "sl": self.sl,
        }


class ExecutionEngine:
    """Validate risk + exchange filters, then place signed Binance Futures orders."""

    def __init__(
        self,
        connector: Any,
        *,
        session_ok: Callable[[], tuple[bool, str]] | None = None,
        max_open_trades: Callable[[], int] | None = None,
        open_trade_count: Callable[[], int] | None = None,
    ):
        self._connector = connector
        self._session_ok = session_ok
        self._max_open_trades = max_open_trades or (lambda: 1)
        self._open_trade_count = open_trade_count or (lambda: 0)
        self._events: deque[ExecutionEvent] = deque(maxlen=64)
        self._filled_client_ids: set[str] = set()
        self._inflight_client_ids: set[str] = set()
        self._duplicate_emitted: set[str] = set()
        self._cool_emit_ts: float = 0.0
        self._cool_emit_key: str = ""
        self._last_error: str | None = None
        self._account_cache: tuple[float, float, float] = (0.0, 0.0, 0.0)
        self._account_cache_ts = 0.0
        self._isolation_check: Callable[[str], tuple[bool, str]] | None = None
        self._close_pending_check: Callable[[str], bool] | None = None
        self._latency_ring: deque[dict[str, Any]] = deque(maxlen=32)
        self.breaker = CircuitBreaker()
        self._unknown_until: dict[str, float] = {}

    def unknown_symbols(self) -> list[str]:
        """Symbols with an order whose outcome is still unproven."""
        now = time.monotonic()
        self._unknown_until = {s: t for s, t in self._unknown_until.items() if t > now}
        return sorted(self._unknown_until)

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def events(self) -> list[dict[str, Any]]:
        return [e.to_dict() for e in self._events]

    def latency_stats(self) -> list[dict[str, Any]]:
        return list(self._latency_ring)

    def set_isolation_hooks(
        self,
        *,
        can_open: Callable[[str], tuple[bool, str]] | None = None,
        close_pending: Callable[[str], bool] | None = None,
    ) -> None:
        self._isolation_check = can_open
        self._close_pending_check = close_pending

    def _emit(
        self,
        signal: ExecutionSignal,
        stage: str,
        *,
        order_id: int | None = None,
        client_order_id: str = "",
        fill_price: float | None = None,
        latency_ms: float | None = None,
        error: str | None = None,
    ) -> None:
        evt = ExecutionEvent(
            ts=int(time.time() * 1000),
            symbol=signal.symbol.upper(),
            side=signal.side.upper(),
            quantity=float(signal.quantity),
            stage=stage,
            leg=signal.leg,
            order_id=order_id,
            client_order_id=client_order_id,
            fill_price=fill_price,
            latency_ms=latency_ms,
            error=error,
            tp=signal.tp,
            sl=signal.sl,
        )
        self._events.appendleft(evt)

    def _log_failure(
        self,
        signal: ExecutionSignal,
        *,
        reason: str,
        http_code: int | None = None,
        binance_code: int | None = None,
        retry_decision: str = "none",
        quantity: float | None = None,
    ) -> None:
        qty = quantity if quantity is not None else signal.quantity
        self._last_error = f"{signal.symbol}: {reason}"
        log.error(
            "EXEC_FAIL ts=%s coin=%s side=%s qty=%s http=%s binance=%s reason=%s retry=%s",
            int(time.time() * 1000),
            signal.symbol,
            signal.side,
            qty,
            http_code,
            binance_code,
            reason,
            retry_decision,
        )

    def _client_order_id(self, signal: ExecutionSignal) -> str:
        base = signal.signal_id or f"{signal.symbol}_{signal.leg}_{signal.magic}"
        digest = hashlib.sha1(base.encode("utf-8")).hexdigest()[:10]
        cid = f"{CLIENT_ID_PREFIX}_{signal.leg}_{digest}"[:36]
        return cid

    def _validate_env(self) -> tuple[bool, str]:
        if os.environ.get("SCANNER_EXEC", "1").strip().lower() in ("0", "false", "off"):
            return False, "SCANNER_EXEC=0"
        if _env_truthy("FORWARD_DRY_RUN"):
            return False, "FORWARD_DRY_RUN"
        return True, ""

    def _validate_session(self) -> tuple[bool, str]:
        if self._session_ok:
            return self._session_ok()
        cfg = self._connector.cfg
        if getattr(cfg, "paper", False):
            return True, ""
        if not cfg.api_key:
            return False, "api_key_missing"
        if getattr(self._connector, "_connected", False):
            return True, ""
        return False, "binance_not_logged_in"

    def _validate_risk(self, signal: ExecutionSignal, info: dict[str, Any], price: float) -> str | None:
        from binance_connector import round_to_step

        qty = round_to_step(float(signal.quantity), float(info.get("stepSize") or 0.001))
        if qty <= 0:
            return "invalid_quantity"
        min_q = float(info.get("minQty") or 0.001)
        if qty < min_q:
            return f"quantity_below_min min={min_q}"
        notional = qty * price
        min_n = float(info.get("minNotional") or info.get("min_notional") or 5.0)
        if notional < min_n:
            return f"min_notional notional={notional:.4f} min={min_n}"
        max_open = int(self._max_open_trades())
        if max_open > 0:
            leg_u = (signal.leg or "").upper()
            side_u = signal.side.upper()
            # Same-symbol recovery longs are exempt; primary short / standalone legs count.
            is_recovery_long = side_u == "BUY" and leg_u in ("LONG1", "LONG2")
            if not is_recovery_long and self._open_trade_count() >= max_open:
                return "max_open_trades"
        return None

    def _validate_short_first(self, signal: ExecutionSignal) -> str | None:
        """Short-first scanner: only recovery LONG1/LONG2 (or desk MANUAL) may BUY."""
        side = signal.side.upper()
        leg = (signal.leg or "").upper()
        if side != "BUY":
            return None
        if leg in ("LONG1", "LONG2", "MANUAL"):
            return None
        return "buy_blocked_short_first_policy"

    def _validate_scanner_leg(self, signal: ExecutionSignal) -> str | None:
        """Scanner multi-leg strategy requires hedge mode on live accounts."""
        leg = (signal.leg or "").upper()
        if leg not in ("SHORT", "LONG1", "LONG2"):
            return None
        if getattr(self._connector.cfg, "paper", False):
            return None
        if hasattr(self._connector, "ensure_hedge_mode"):
            ok, err = self._connector.ensure_hedge_mode()
            if not ok:
                return f"hedge_mode_required:{err}"
        return None

    def warm_margin_cache(self, free: float) -> None:
        """Update free-margin cache from status/account polls (avoids REST on manual tap)."""
        now = time.time()
        self._account_cache = (float(free), 0.0, now)
        self._account_cache_ts = now

    def _available_margin(self, *, allow_stale_sec: float = 2.0) -> float | None:
        """Return free margin, or None if unknown (never treat unknown as 0)."""
        now = time.time()
        if self._account_cache_ts > 0 and now - self._account_cache_ts < allow_stale_sec:
            return self._account_cache[0]
        cfg = self._connector.cfg
        if getattr(cfg, "paper", False) or not cfg.api_key:
            return 1e9
        # Testnet /account is the measured 2k-3k used-weight call (see binance_connector). Every
        # entry and hedge paid it. Use what status polls warmed; the exchange still rejects a
        # real shortfall, and unknown margin must not false-block.
        if getattr(cfg, "testnet", False):
            return self._account_cache[0] if self._account_cache_ts > 0 else None
        try:
            acct = self._connector._request("GET", "/fapi/v2/account", signed=True)
            wallet = float(acct.get("totalWalletBalance") or 0)
            free = float(acct.get("availableBalance", 0))
            if hasattr(self._connector, "_spendable_margin"):
                free = self._connector._spendable_margin(
                    wallet,
                    free,
                    float(acct.get("totalUnrealizedProfit") or 0),
                    float(acct.get("maxWithdrawAmount") or 0),
                )
            self._account_cache = (free, 0.0, now)
            self._account_cache_ts = now
            return free
        except Exception as e:
            log.warning("margin cache refresh: %s", e)
            if self._account_cache_ts > 0:
                return self._account_cache[0]
            return None

    def _position_confirmed(self, sym: str) -> bool:
        """True when the exchange shows the leg we just filled. The cached book lags a fill,
        so the TP used to be skipped as "already_flat" right after every entry."""
        conn = self._connector
        for i in range(3):
            try:
                try:
                    if conn.has_open_position(sym, fresh=True):
                        return True
                except TypeError:
                    if conn.has_open_position(sym):
                        return True
            except Exception:
                return True  # unknown book: placing a reduce-side TP is the safer default
            if self._close_pending_check and self._close_pending_check(sym):
                return False
            time.sleep(0.4 * (i + 1))
        return False

    def _resolve_unknown(self, sym: str, client_id: str, reference_price: float) -> dict[str, Any] | None:
        """Ask the exchange what became of an order whose reply was lost.

        Returns a fill, or None when no fill can be proven. None never means "safe to resend":
        a filled id is not rejected on reuse, and a stalled request can land after a lookup.
        Resending waits for the scanner's stale-submit TTL, which outlasts recvWindow.
        """
        conn = self._connector
        if hasattr(conn, "lookup_client_order"):
            state, order = conn.lookup_client_order(sym, client_id)
        elif hasattr(conn, "query_order_by_client_id"):
            order = conn.query_order_by_client_id(sym, client_id)
            state = "found" if order else "unknown"
        else:
            return None
        if state != "found" or not order:
            log.warning("EXEC_UNKNOWN coin=%s client_id=%s lookup=%s", sym, client_id, state)
            return None
        executed = float(order.get("executedQty") or 0)
        if executed <= 0:
            log.warning("EXEC_UNKNOWN coin=%s client_id=%s status=%s", sym, client_id, order.get("status"))
            return None
        orig = float(order.get("origQty") or 0)
        return {
            "ok": True,
            "fill_price": float(order.get("avgPrice") or 0) or reference_price,
            "quantity": executed,
            "partial": orig > 0 and executed < orig - 1e-12,
            "order_id": order.get("orderId"),
        }

    def execute(self, signal: ExecutionSignal, *, manual: bool = False) -> ExecutionResult:
        t0 = time.perf_counter()
        sym = signal.symbol.upper()
        side = signal.side.upper()
        result = ExecutionResult(ok=False, symbol=sym, side=side, quantity=float(signal.quantity))

        if _env_truthy("FORWARD_DRY_RUN"):
            result.error = "FORWARD_DRY_RUN"
            result.stage = "blocked_env"
            self._log_failure(signal, reason=result.error, retry_decision="no_retry_env")
            self._emit(signal, "blocked", error=result.error)
            return result

        if not manual:
            ok_env, env_reason = self._validate_env()
            if not ok_env:
                result.error = env_reason
                result.stage = "blocked_env"
                self._log_failure(signal, reason=env_reason, retry_decision="no_retry_env")
                self._emit(signal, "blocked", error=env_reason)
                return result

        ok_sess, sess_reason = self._validate_session()
        if not ok_sess:
            result.error = sess_reason
            result.stage = "blocked_session"
            self._log_failure(signal, reason=sess_reason, retry_decision="no_retry_session")
            self._emit(signal, "blocked", error=sess_reason)
            return result

        if signal.reference_price <= 0:
            result.error = "invalid_reference_price"
            result.stage = "validation_failed"
            self._log_failure(signal, reason=result.error)
            self._emit(signal, "validation_failed", error=result.error)
            return result

        # Do not spam validation_failed/invalid_symbol while Binance REST is cooling.
        cool_left = 0.0
        try:
            cool_left = float(getattr(self._connector, "rest_cooling_left", lambda: 0.0)() or 0.0)
        except Exception:
            cool_left = 0.0
        if cool_left > 0.25 and not manual:
            reason = getattr(self._connector, "_rest_cool_reason", "") or "418"
            result.error = f"rest_cooling ({reason}) {cool_left:.0f}s left"
            result.stage = "rest_cooling"
            key = f"{sym}:{side}:{int(cool_left // 5)}"
            now = time.time()
            if key != self._cool_emit_key or now - self._cool_emit_ts >= 8.0:
                self._cool_emit_key = key
                self._cool_emit_ts = now
                self._log_failure(signal, reason=result.error, retry_decision="retry_after_cool")
                self._emit(signal, "rest_cooling", error=result.error)
            return result

        # Every risk-increasing path (scanner + manual) must pass isolation / close_pending.
        if self._close_pending_check and self._close_pending_check(sym):
            result.error = "close_pending"
            result.stage = "blocked_close_pending"
            self._log_failure(signal, reason=result.error, retry_decision="no_retry_close")
            self._emit(signal, "blocked", error=result.error)
            return result

        if self._isolation_check:
            ok_iso, iso_reason = self._isolation_check(sym)
            if not ok_iso:
                result.error = iso_reason
                result.stage = "blocked_isolation"
                self._log_failure(signal, reason=iso_reason, retry_decision="no_retry_isolation")
                self._emit(signal, "blocked", error=iso_reason)
                return result

        client_id = self._client_order_id(signal)
        result.client_order_id = client_id
        if client_id in self._filled_client_ids:
            result.error = "duplicate_order"
            result.stage = "duplicate"
            if client_id not in self._duplicate_emitted:
                self._duplicate_emitted.add(client_id)
                self._log_failure(signal, reason="duplicate_order", retry_decision="no_retry_duplicate")
                self._emit(signal, "duplicate", client_order_id=client_id, error=result.error)
            return result
        if client_id in self._inflight_client_ids:
            result.error = "order_in_flight"
            result.stage = "in_flight"
            if client_id not in self._duplicate_emitted:
                self._emit(signal, "in_flight", client_order_id=client_id, error=result.error)
            return result

        try:
            info = self._connector.get_symbol_spec(sym)
        except Exception as e:
            msg = str(e)
            if "cooling" in msg.lower() or "418" in msg or "429" in msg:
                result.error = f"rest_cooling: {msg}"
                result.stage = "rest_cooling"
                key = f"{sym}:cool_spec"
                now = time.time()
                if key != self._cool_emit_key or now - self._cool_emit_ts >= 8.0:
                    self._cool_emit_key = key
                    self._cool_emit_ts = now
                    self._log_failure(signal, reason=msg, retry_decision="retry_after_cool")
                    self._emit(signal, "rest_cooling", error=result.error)
                return result
            result.error = f"invalid_symbol: {e}"
            result.stage = "validation_failed"
            self._log_failure(signal, reason=str(e))
            self._emit(signal, "validation_failed", error=result.error)
            return result

        risk_err = self._validate_risk(signal, info, signal.reference_price)
        if risk_err:
            result.error = risk_err
            result.stage = "risk_blocked"
            self._log_failure(signal, reason=risk_err, retry_decision="no_retry_risk")
            self._emit(signal, "risk_blocked", error=risk_err)
            return result

        leg_err = self._validate_scanner_leg(signal)
        if leg_err:
            result.error = leg_err
            result.stage = "blocked_leg_policy"
            self._log_failure(signal, reason=leg_err, retry_decision="no_retry_policy")
            self._emit(signal, "blocked", error=leg_err)
            return result

        short_err = self._validate_short_first(signal)
        if short_err:
            result.error = short_err
            result.stage = "blocked_short_first"
            self._log_failure(signal, reason=short_err, retry_decision="no_retry_policy")
            self._emit(signal, "blocked", error=short_err)
            return result

        policy_lev = required_leverage(signal.leg, signal.side)
        if policy_lev is not None and int(signal.leverage) != policy_lev:
            log.info(
                "leverage policy %s %s: %sx -> %sx",
                sym,
                signal.leg,
                signal.leverage,
                policy_lev,
            )
        signal.leverage = apply_leverage_policy(signal.leg, signal.side, signal.leverage)
        exchange_lev = exchange_leverage(signal.leg, signal.side)

        # Manual desk: tolerate slightly staler margin (avoid account REST on every tap).
        # Manual: trust status-warmed margin longer so taps never block on account REST.
        free = self._available_margin(allow_stale_sec=30.0 if manual else 2.0)
        notional = float(signal.quantity) * signal.reference_price
        margin_need = notional / max(exchange_lev, 1) * 1.05
        # Unknown margin (None) must NOT false-block — only block when we know free < need.
        if free is not None and free < margin_need:
            result.error = f"insufficient_margin free={free:.2f}"
            result.stage = "risk_blocked"
            self._log_failure(signal, reason=result.error, retry_decision="retry_on_margin")
            self._emit(signal, "risk_blocked", error=result.error)
            return result

        self._emit(signal, "sending", client_order_id=client_id)
        self._inflight_client_ids.add(client_id)

        try:
            try:
                self._connector.prepare_symbol_cached(sym, exchange_lev, "ISOLATED")
                # Manual: prepare_symbol_cached already set leverage; skip sync positionRisk.
                # Auto: ensure_exchange_leverage is a no-op when prepare cache is warm.
                if not manual and hasattr(self._connector, "ensure_exchange_leverage"):
                    if self._connector.ensure_exchange_leverage(sym, exchange_lev) is False:
                        # The leg would fill at whatever leverage the symbol still holds.
                        result.error = f"leverage_unconfirmed:{exchange_lev}x"
                        result.stage = "failed"
                        self._log_failure(signal, reason=result.error, retry_decision="no_retry_prepare")
                        self._emit(signal, "failed", client_order_id=client_id, error=result.error)
                        return result
            except Exception as e:  # noqa: BLE001
                # Nothing was sent. A raised prepare used to skip the rest of the tick.
                result.error = f"prepare_failed: {e}"
                result.stage = "failed"
                self._log_failure(signal, reason=result.error, retry_decision="no_retry_prepare")
                self._emit(signal, "failed", client_order_id=client_id, error=result.error)
                return result
            last_err: Exception | None = None
            for attempt in range(MAX_RETRIES + 1):
                try:
                    order_resp = self._connector.place_market_order(
                        sym,
                        side,
                        float(signal.quantity),
                        client_order_id=client_id,
                        reference_price=signal.reference_price,
                        leverage=signal.leverage,
                        leg=signal.leg,
                    )
                    result.retry_count = attempt
                    if not order_resp.get("ok"):
                        err = str(order_resp.get("error") or "order_failed")
                        code = order_resp.get("binance_code")
                        http = order_resp.get("http_code")
                        retryable = bool(order_resp.get("retryable"))
                        unknown = bool(order_resp.get("outcome_unknown")) or (
                            retryable and "timeout" in err.lower()
                        )
                        if unknown:
                            self.breaker.record_failure("orders", err)
                            recovered = self._resolve_unknown(sym, client_id, signal.reference_price)
                            if recovered is None:
                                # No resend: only the stale-submit TTL can prove it never landed.
                                self._unknown_until[sym] = time.monotonic() + UNKNOWN_HOLD_S
                                result.error = f"uncertain_fill:{err}"
                                result.stage = "uncertain_fill"
                                result.binance_code = code
                                result.http_code = http
                                result.retry_decision = "no_retry_outcome_unknown"
                                self._log_failure(
                                    signal,
                                    reason=result.error,
                                    http_code=http,
                                    binance_code=code,
                                    retry_decision=result.retry_decision,
                                )
                                self._emit(signal, result.stage, client_order_id=client_id, error=result.error)
                                return result
                            order_resp = recovered
                            log.info(
                                "EXEC_RECOVERED coin=%s client_id=%s order=%s after %s",
                                sym,
                                client_id,
                                order_resp.get("order_id"),
                                err,
                            )
                        if not order_resp.get("ok"):
                            result.error = err
                            result.binance_code = code
                            result.http_code = http
                            if retryable and attempt < MAX_RETRIES:
                                wait = RETRY_BACKOFF_MS[min(attempt, len(RETRY_BACKOFF_MS) - 1)] / 1000.0
                                result.retry_decision = f"retry_{attempt + 1}_in_{wait}s"
                                log.warning(
                                    "EXEC_RETRY coin=%s attempt=%s wait=%.3fs err=%s",
                                    sym,
                                    attempt + 1,
                                    wait,
                                    err,
                                )
                                time.sleep(wait)
                                continue
                            result.stage = "rejected"
                            result.retry_decision = "no_retry"
                            # Final uncertain timeout — do not tell UI to blindly re-fire.
                            if "timeout" in err.lower() or "timed out" in err.lower():
                                result.error = f"uncertain_fill:{err}"
                                result.stage = "uncertain_fill"
                            self._log_failure(
                                signal,
                                reason=result.error,
                                http_code=http,
                                binance_code=code,
                                retry_decision=result.retry_decision,
                            )
                            self._emit(signal, result.stage, client_order_id=client_id, error=result.error)
                            return result
                        # recovered fill — fall through to success handling below
                    if not order_resp.get("ok"):
                        continue

                    fill = float(order_resp.get("fill_price") or signal.reference_price)
                    order_id = order_resp.get("order_id")
                    latency = round((time.perf_counter() - t0) * 1000, 1)
                    signal_to_ack = None
                    if signal.signal_ts_ms > 0:
                        signal_to_ack = round(time.time() * 1000 - signal.signal_ts_ms, 1)
                    result.ok = True
                    self.breaker.record_success("orders")
                    if order_resp.get("partial"):
                        # Book what filled. Full fills keep the requested size so sizing is unchanged.
                        result.quantity = float(order_resp.get("quantity") or signal.quantity)
                        log.warning(
                            "EXEC_PARTIAL coin=%s client_id=%s requested=%s filled=%s",
                            sym,
                            client_id,
                            signal.quantity,
                            result.quantity,
                        )
                    result.fill_price = fill
                    result.order_id = order_id
                    result.latency_ms = latency
                    result.signal_to_ack_ms = signal_to_ack
                    result.stage = "filled"
                    result.retry_decision = "success" if attempt else "none"
                    self._filled_client_ids.add(client_id)
                    self._last_error = None
                    self._latency_ring.appendleft(
                        {
                            "ts": int(time.time() * 1000),
                            "symbol": sym,
                            "leg": signal.leg,
                            "latency_ms": latency,
                            "signal_to_ack_ms": signal_to_ack,
                            "order_id": order_id,
                            "manual": manual,
                        }
                    )
                    self._emit(
                        signal,
                        "filled",
                        order_id=order_id,
                        client_order_id=client_id,
                        fill_price=fill,
                        latency_ms=latency,
                    )
                    log.info(
                        "EXEC_OK coin=%s side=%s qty=%s fill=%s ref=%s leg=%s order_id=%s latency_ms=%s signal_to_ack_ms=%s retries=%s manual=%s",
                        sym,
                        side,
                        order_resp.get("quantity"),
                        fill,
                        signal.reference_price,
                        signal.leg,
                        order_id,
                        latency,
                        signal_to_ack,
                        attempt,
                        manual,
                    )

                    def _place_tp_and_lev() -> None:
                        # Never place TP after a close started / position already flat.
                        if self._close_pending_check and self._close_pending_check(sym):
                            log.info("EXEC_TP_SKIP coin=%s close_pending", sym)
                            return
                        if hasattr(self._connector, "has_open_position") and not self._position_confirmed(sym):
                            log.info("EXEC_TP_SKIP coin=%s already_flat", sym)
                            return
                        if signal.tp is not None:
                            try:
                                tp_price = float(signal.tp)
                                ref = float(signal.reference_price or 0)
                                fill_px = float(fill or 0)
                                if fill_px > 0 and ref > 0:
                                    side_u = side.upper()
                                    leg_u = (signal.leg or "").upper()
                                    if side_u == "SELL" or leg_u == "SHORT":
                                        if signal.tp < ref:
                                            pct = (ref - float(signal.tp)) / ref
                                            tp_price = fill_px * (1.0 - pct)
                                    elif side_u == "BUY" or leg_u.startswith("LONG"):
                                        if signal.tp > ref:
                                            pct = (float(signal.tp) - ref) / ref
                                            tp_price = fill_px * (1.0 + pct)
                                tp_resp = self._connector.place_tp_market(
                                    sym,
                                    side,
                                    tp_price,
                                    float(order_resp.get("quantity") or signal.quantity),
                                    client_id=f"{client_id}_TP",
                                )
                                if tp_resp.get("ok"):
                                    result.tp_order_id = tp_resp.get("order_id")
                                    log.info(
                                        "EXEC_TP_OK coin=%s tp=%s order=%s",
                                        sym,
                                        tp_price,
                                        tp_resp.get("order_id"),
                                    )
                                    self._emit(
                                        signal,
                                        "tp_placed",
                                        order_id=tp_resp.get("order_id"),
                                        client_order_id=f"{client_id}_TP",
                                    )
                                else:
                                    # A refused TP used to vanish here, so the log could not
                                    # show whether exits were resting or scanner-only.
                                    log.warning("EXEC_TP_REJECTED coin=%s err=%s", sym, tp_resp.get("error"))
                                    self._emit(signal, "tp_failed", error=str(tp_resp.get("error")))
                            except Exception as e:
                                log.warning("EXEC_TP_FAIL coin=%s err=%s", sym, e)
                                self._emit(signal, "tp_failed", error=str(e))
                        if signal.sl is not None and hasattr(self._connector, "place_sl_market"):
                            try:
                                sl_price = float(signal.sl)
                                ref = float(signal.reference_price or 0)
                                fill_px = float(fill or 0)
                                if fill_px > 0 and ref > 0:
                                    # Same % distance from the real fill as the rule measures.
                                    sl_price = fill_px * (sl_price / ref)
                                sl_resp = self._connector.place_sl_market(
                                    sym,
                                    side,
                                    sl_price,
                                    float(order_resp.get("quantity") or signal.quantity),
                                    client_id=f"{client_id}_SL",
                                )
                                if sl_resp.get("ok"):
                                    log.info("EXEC_SL_OK coin=%s sl=%s order=%s", sym, sl_price, sl_resp.get("order_id"))
                                else:
                                    log.warning("EXEC_SL_REJECTED coin=%s err=%s", sym, sl_resp.get("error"))
                            except Exception as e:
                                log.warning("EXEC_SL_FAIL coin=%s err=%s", sym, e)
                        if hasattr(self._connector, "ensure_exchange_leverage"):
                            self._connector.ensure_exchange_leverage(sym, exchange_lev)

                    # Manual: return fill ACK immediately — TP/leverage follow in background.
                    if manual:
                        import threading

                        threading.Thread(
                            target=_place_tp_and_lev,
                            daemon=True,
                            name=f"manual-tp-{sym}",
                        ).start()
                    else:
                        _place_tp_and_lev()

                    return result
                except Exception as e:
                    last_err = e
                    err = str(e)
                    code = _parse_binance_code(err)
                    # Raised past place_market_order's own handling, so the outcome is unknown.
                    self.breaker.record_failure("orders", err)
                    recovered = self._resolve_unknown(sym, client_id, signal.reference_price)
                    if recovered is not None:
                        result.ok = True
                        result.fill_price = float(recovered["fill_price"])
                        result.order_id = recovered.get("order_id")
                        result.latency_ms = round((time.perf_counter() - t0) * 1000, 1)
                        result.stage = "filled"
                        result.retry_count = attempt
                        if recovered.get("partial"):
                            result.quantity = float(recovered["quantity"])
                        self._filled_client_ids.add(client_id)
                        log.info("EXEC_RECOVERED_EXC coin=%s order=%s", sym, result.order_id)
                        return result
                    self._unknown_until[sym] = time.monotonic() + UNKNOWN_HOLD_S
                    err = f"uncertain_fill:{err}"
                    last_err = RuntimeError(err)
                    break

            err = str(last_err) if last_err else "order_failed"
            if err.startswith("uncertain_fill:"):
                result.stage = "uncertain_fill"
            elif "timeout" in err.lower() or "timed out" in err.lower():
                err = f"uncertain_fill:{err}"
                result.stage = "uncertain_fill"
            else:
                result.stage = "failed"
            result.error = err
            result.binance_code = _parse_binance_code(err)
            result.latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            self._log_failure(signal, reason=err, binance_code=result.binance_code)
            self._emit(signal, result.stage, client_order_id=client_id, error=err, latency_ms=result.latency_ms)
            return result
        finally:
            self._inflight_client_ids.discard(client_id)
