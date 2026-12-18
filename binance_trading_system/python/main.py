"""
FastAPI service: REST bridge between BSV3.2 desk/app and Binance USD-M Futures.
Mirrors mt5_trading_system/python/main.py API surface on port 8766.
"""

from __future__ import annotations

import logging
import os
import re
import time
import asyncio
import threading
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager

from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from binance_connector import BinanceConnector, PositionsUnavailable, config_from_env, _truthy
from position_manager import PositionManager
from tick_stream import BinanceTickStream
from momentum_scanner import MomentumScanner
from scanner_stream import BinanceScannerStream
from user_data_stream import BinanceUserDataStream
from pair_isolation import pair_gate
from execution_engine import ExecutionSignal
from leverage_policy import SHORT_LEVERAGE
from app_config import ensure_valid_or_exit, load_settings
from logging_setup import setup_logging
from session_store import clear_binance_session, encryption_status, load_binance_session, save_binance_session
from api_key_policy import check_api_key, connector_fetcher
from frozen_strategy import verify_frozen_contract_or_raise
from strategy_mode import strategy_mode_snapshot

_settings = load_settings()
setup_logging(_settings.log_dir, os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger("binance_api")
log.info("Bilshenz env=%s paper=%s testnet=%s", _settings.env, _settings.paper, _settings.testnet)
_mode = strategy_mode_snapshot()
log.info(
    "strategy_mode=%s research_enabled=%s (live execution stays short_first_v1 until wired)",
    _mode["strategy_mode"],
    _mode["research_enabled"],
)

try:
    _frozen = verify_frozen_contract_or_raise()
    log.info(
        "frozen strategy contract OK id=%s primary=%s/%s recovery=%s/%s",
        _frozen.get("strategy_id"),
        _frozen["primary"]["leg"],
        _frozen["primary"]["partition_pct"],
        _frozen["recovery"]["leg1"],
        _frozen["recovery"]["partition_pct"],
    )
except AssertionError as e:
    # Refuse silent policy drift — halt new scanner execution until contract is restored.
    log.critical("FROZEN STRATEGY CONTRACT BROKEN — scanner exec halted: %s", e)
    os.environ["SCANNER_EXEC"] = "0"
    _frozen = None
except Exception as e:
    log.critical("frozen strategy verify failed — scanner exec halted: %s", e)
    os.environ["SCANNER_EXEC"] = "0"
    _frozen = None

BRIDGE_TOKEN = _settings.bridge_token or os.environ.get("BRIDGE_TOKEN", "").strip()
_PUBLIC_PATHS = frozenset({"/health", "/health/ready", "/ping", "/docs", "/openapi.json"})
# Unsigned Binance market data — safe without bridge token (home M30 feed).
_PUBLIC_QUOTE_PREFIXES = ("/api/tick/", "/api/bars/", "/api/symbol/", "/api/scanner/", "/api/symbols")


def _env_testnet_default() -> bool:
    """Startup preference from env; login/session may switch testnet <-> mainnet."""
    return _truthy(os.environ.get("BINANCE_TESTNET", "0"))


def _is_public_quote(path: str) -> bool:
    return any(path.startswith(p) for p in _PUBLIC_QUOTE_PREFIXES)
_SENSITIVE_PATHS = frozenset({"/api/login", "/api/order", "/api/attach", "/api/logout", "/api/margin"})
# Close paths are never rate-limited — emergency manual flatten must always work.
_TRADE_PATHS = frozenset({"/api/close", "/api/close-all", "/api/scanner/close"})
_rate_buckets: dict[str, list[float]] = defaultdict(list)
_DEFAULT_SYMBOL = (os.environ.get("BINANCE_SYMBOL") or "BTCUSDT").strip().upper()

# Idempotent close ops — prevent duplicate MARKET closes from double-taps / retries.
_close_ops_lock = threading.Lock()
_close_ops: dict[str, dict[str, Any]] = {}
_CLOSE_OP_TTL_S = 120.0


def _close_op_prune(now: float | None = None) -> None:
    t = now if now is not None else time.time()
    dead = [k for k, v in _close_ops.items() if t - float(v.get("ts") or 0) > _CLOSE_OP_TTL_S]
    for k in dead:
        _close_ops.pop(k, None)


def _close_op_begin(op_id: str) -> dict[str, Any] | None:
    """Return cached result if replay; raise 409 if in-flight; else mark CLOSING."""
    with _close_ops_lock:
        _close_op_prune()
        existing = _close_ops.get(op_id)
        if existing:
            st = str(existing.get("status") or "")
            if st == "CLOSED" and isinstance(existing.get("result"), dict):
                return dict(existing["result"])
            if st == "CLOSING":
                raise HTTPException(
                    status_code=409,
                    detail={
                        "ok": False,
                        "error": "close_in_progress",
                        "close_operation_id": op_id,
                        "status": "CLOSING",
                    },
                )
            if st == "CLOSE_FAILED" and isinstance(existing.get("result"), dict):
                # Allow retry with same id after failure — clear and re-enter.
                pass
        _close_ops[op_id] = {"status": "CLOSING", "ts": time.time(), "result": None}
    return None


def _close_op_finish(op_id: str, *, ok: bool, result: dict[str, Any]) -> None:
    with _close_ops_lock:
        _close_ops[op_id] = {
            "status": "CLOSED" if ok else "CLOSE_FAILED",
            "ts": time.time(),
            "result": dict(result),
        }


def _rate_ok(client_key: str, max_per_min: int = 20, *, path: str = "") -> bool:
    now = time.time()
    bucket_key = f"{client_key}:{path}" if path else client_key
    window = [t for t in _rate_buckets[bucket_key] if now - t < 60]
    if len(window) >= max_per_min:
        _rate_buckets[bucket_key] = window
        return False
    window.append(now)
    _rate_buckets[bucket_key] = window
    return True


def _rate_limit_key(request: Request) -> str:
    """Per authenticated client — avoids one mobile user blocking others behind desk proxy."""
    token = _token_from_request(request)
    if token:
        return f"tok:{token[:24]}"
    return _client_key(request)


def _client_key(request: Request) -> str:
    fwd = request.headers.get("X-Forwarded-For")
    if fwd:
        return fwd.split(",")[0].strip()
    if request.client:
        return request.client.host
    return "unknown"


def _token_from_request(request: Request) -> str:
    token = request.headers.get("X-Bridge-Token", "").strip()
    auth = request.headers.get("Authorization", "").strip()
    if auth.lower().startswith("bearer "):
        token = token or auth[7:].strip()
    if not token:
        token = request.query_params.get("token", "").strip()
    return token


def _bridge_token_ok(request: Request) -> bool:
    if not BRIDGE_TOKEN:
        return True
    return _token_from_request(request) == BRIDGE_TOKEN


def _ws_token_ok(websocket: WebSocket) -> bool:
    if not BRIDGE_TOKEN:
        return True
    token = websocket.headers.get("X-Bridge-Token", "").strip()
    auth = websocket.headers.get("Authorization", "").strip()
    if auth.lower().startswith("bearer "):
        token = token or auth[7:].strip()
    if not token:
        token = websocket.query_params.get("token", "").strip()
    return token == BRIDGE_TOKEN


if __name__ == "__main__":
    # Two bridges on one key double-trade the account. The port only fails after startup, so
    # take this first. It covers one host: the old server and Oracle cannot see each other.
    from execution_guard import InstanceLock, default_lock_path

    _instance_lock = InstanceLock(default_lock_path())
    if not _instance_lock.acquire():
        log.error("DUPLICATE_WORKER another bridge holds %s, exiting", _instance_lock.path)
        raise SystemExit(3)

connector = BinanceConnector(config_from_env())
pos_mgr = PositionManager(connector)
pos_mgr.start()

tick_stream = BinanceTickStream(
    get_testnet=lambda: connector.cfg.testnet,
    default_symbol=_DEFAULT_SYMBOL,
)
# Sep quiet-REST: book_ticker prefers WS cache — never 2s REST spam for mid.
connector.set_tick_provider(lambda sym: tick_stream.get_tick(str(sym), max_age_sec=8.0))

_scanner_payload: dict = {}
_app_loop: asyncio.AbstractEventLoop | None = None


def _on_scanner_snapshot(payload: dict | list) -> None:
    global _scanner_payload
    if isinstance(payload, list):
        payload = momentum_scanner.full_snapshot()
    _scanner_payload = payload
    scanner_stream.set_snapshot(payload)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        loop.create_task(scanner_stream.broadcast_snapshot(payload))
    elif _app_loop and _app_loop.is_running():
        # Ticks arrive on worker threads; without this the push was dropped and every
        # app fell back to 2 s REST polling of /api/scanner/snapshot.
        asyncio.run_coroutine_threadsafe(scanner_stream.broadcast_snapshot(payload), _app_loop)


def _flush_scanner_snapshot() -> None:
    """Push fresh exec/session state to REST cache + all scanner WS clients immediately."""
    momentum_scanner.invalidate_session_cache()
    payload = momentum_scanner.full_snapshot()
    global _scanner_payload
    _scanner_payload = payload
    scanner_stream.set_snapshot(payload)
    momentum_scanner._last_broadcast = time.time()
    if _app_loop and _app_loop.is_running():
        asyncio.run_coroutine_threadsafe(scanner_stream.broadcast_snapshot(payload), _app_loop)
    else:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(scanner_stream.broadcast_snapshot(payload))
        except RuntimeError:
            pass


momentum_scanner = MomentumScanner(
    connector=connector,
    get_testnet=lambda: connector.cfg.testnet,
    on_snapshot=_on_scanner_snapshot,
)
momentum_scanner.require_startup_recovery()

scanner_stream = BinanceScannerStream(
    get_testnet=lambda: connector.cfg.testnet,
    on_tick=lambda sym, price, ts, pct_24h=None, quote_vol=None: momentum_scanner.on_tick(
        sym, price, ts, pct_24h, quote_vol
    ),
    load_symbols=lambda: connector.list_usdt_perpetual_symbols(),
    get_snapshot=lambda: momentum_scanner.full_snapshot(),
    rest_pause_left=lambda: connector.rest_cooling_left(),
)

user_data_stream = BinanceUserDataStream(
    connector,
    get_testnet=lambda: connector.cfg.testnet,
    on_event=lambda _evt: pair_gate.touch_sync(),
)


async def _restart_streams_for_mode(reason: str) -> None:
    """Reconnect WS/REST feeds after testnet <-> mainnet switch."""
    log.info(
        "restarting market streams (%s) mode=%s",
        reason,
        "testnet" if connector.cfg.testnet else "mainnet",
    )
    try:
        await user_data_stream.stop()
    except Exception as e:
        log.warning("user stream stop: %s", e)
    try:
        await tick_stream.stop()
    except Exception as e:
        log.warning("tick stream stop: %s", e)
    try:
        await scanner_stream.stop()
    except Exception as e:
        log.warning("scanner stream stop: %s", e)
    await tick_stream.start()
    await scanner_stream.start()
    await user_data_stream.start()


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _app_loop
    _app_loop = asyncio.get_running_loop()
    await tick_stream.start()

    async def _seed_scanner_history() -> None:
        # Wait for weight from exchangeInfo/account boot to settle before kline fan-out.
        # Sep quiet: never seed into an already-hot minute (12×klines was the restart HARD spike).
        await asyncio.sleep(20.0)
        try:
            # "Deferred" used to mean never: a hot minute at boot left the scanner without history.
            for _ in range(20):
                pause = getattr(connector, "_weight_pause_left", None)
                weight_left = float(pause() or 0.0) if callable(pause) else 0.0
                used = float(getattr(connector, "used_weight_1m", lambda: 0.0)() or 0.0)
                if connector.rest_cooling_left() <= 0.5 and weight_left <= 0.05 and used < 800.0:
                    n = await asyncio.to_thread(momentum_scanner.seed_history_from_klines)
                    log.info("scanner history seed complete (%s)", n)
                    _flush_scanner_snapshot()
                    return
                log.info("scanner history seed waiting (weight cool %.0fs, used %.0f)", weight_left, used)
                await asyncio.sleep(30.0)
            log.warning("scanner history seed gave up — REST stayed busy for 10 minutes")
        except Exception as se:
            log.warning("scanner history seed failed: %s", se)

    async def load_scanner_symbols() -> None:
        """Load full USDT perpetual universe. Never stick on the 3-coin fallback after a 418/cool boot."""
        attempt = 0
        while True:
            attempt += 1
            try:
                if connector.rest_cooling_left() > 0.5:
                    await asyncio.sleep(min(30.0, connector.rest_cooling_left() + 1.0))
                    continue
                syms = await asyncio.to_thread(connector.list_usdt_perpetual_symbols)
                if len(syms) >= 50:
                    momentum_scanner.load_symbols(syms)
                    log.info("scanner loaded %s USDT perpetual symbols", len(syms))
                    asyncio.create_task(_seed_scanner_history())
                    return
                log.warning("scanner symbol load attempt %s: only %s symbols (want >=50)", attempt, len(syms))
            except Exception as e:
                log.warning("scanner symbol load attempt %s: %s", attempt, e)
            if attempt == 4 and len(getattr(momentum_scanner, "_coins", {}) or {}) < 50:
                # Temporary UI so the desk is not empty during a ban — keep retrying.
                momentum_scanner.load_symbols(["BTCUSDT", "ETHUSDT", "BNBUSDT"])
                log.warning("scanner using temporary fallback symbol list (3) — will retry full universe")
                _flush_scanner_snapshot()
            await asyncio.sleep(min(60.0, 2.0 * attempt))

    async def refresh_24h_loop() -> None:
        # Sep quiet: do NOT stampede ticker/24hr+premiumIndex on boot beside exchangeInfo.
        started = time.time()
        await asyncio.sleep(90.0)
        while True:
            try:
                pause = getattr(connector, "_weight_pause_left", None)
                weight_left = float(pause() or 0.0) if callable(pause) else 0.0
                used = float(getattr(connector, "used_weight_1m", lambda: 0.0)() or 0.0)
                age = momentum_scanner.market_stats_age_s()
                waited = (time.time() - started) if age is None else age
                busy = weight_left > 0.05 or used >= 800.0
                # A busy weight gate may delay this refresh, never stop it: no 24h stats, no trades.
                if connector.rest_cooling_left() > 0.5 or (busy and waited < 400.0):
                    await asyncio.sleep(30.0)
                    continue
                tracked = int((momentum_scanner.status() or {}).get("symbols_tracked") or 0)
                if tracked < 50:
                    try:
                        syms = await asyncio.to_thread(connector.list_usdt_perpetual_symbols)
                        if len(syms) >= 50:
                            momentum_scanner.load_symbols(syms)
                            log.info("scanner recovered full universe (%s was %s)", len(syms), tracked)
                            asyncio.create_task(_seed_scanner_history())
                    except Exception as re:
                        log.warning("scanner universe recovery: %s", re)
                pct_map = await asyncio.to_thread(connector.ticker_24h_map)
                vol_map = await asyncio.to_thread(connector.ticker_24h_volume_map)
                n = await asyncio.to_thread(momentum_scanner.apply_24h_pct_map, pct_map)
                nv = await asyncio.to_thread(momentum_scanner.apply_volume_map, vol_map)
                fund_map = await asyncio.to_thread(connector.funding_rate_map)
                nf = await asyncio.to_thread(momentum_scanner.apply_funding_rate_map, fund_map)
                if n or nv or nf:
                    log.info("scanner market stats pct=%s vol=%s fund=%s", n, nv, nf)
                    _flush_scanner_snapshot()
                # Idle: 180s + cold gate (was 45s stampede). Retry sooner when Binance gave no figures.
                await asyncio.sleep(180.0 if n else 30.0)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("24h refresh loop: %s", e)
                await asyncio.sleep(30.0)

    asyncio.create_task(load_scanner_symbols())
    asyncio.create_task(refresh_24h_loop())
    await scanner_stream.start()

    async def start_user_stream() -> None:
        await user_data_stream.start()

    asyncio.create_task(start_user_stream())

    async def restore_persisted_session() -> None:
        if connector._connected:
            return
        boot_tn = bool(connector.cfg.testnet)
        if _truthy(os.environ.get("BINANCE_PAPER", "0")):
            connector.cfg.paper = True
            connector.configure(
                os.environ.get("BINANCE_API_KEY", ""),
                os.environ.get("BINANCE_API_SECRET", ""),
                _env_testnet_default(),
            )
            if connector.status_snapshot().get("connected"):
                log.info("Binance paper session restored from env")
                _flush_scanner_snapshot()
            return
        stored = await asyncio.to_thread(load_binance_session)
        if stored:
            prefer_tn = _env_testnet_default()
            force_mainnet = os.environ.get("BINANCE_FORCE_MAINNET", "").strip().lower() in (
                "1",
                "true",
                "yes",
                "on",
            )
            # BINANCE_TESTNET=1 locks strategy testing to testnet (no silent mainnet fallback).
            force_testnet = prefer_tn or os.environ.get("BINANCE_FORCE_TESTNET", "").strip().lower() in (
                "1",
                "true",
                "yes",
                "on",
            )
            stored_tn = bool(stored.get("testnet", False))
            if force_testnet and not force_mainnet:
                if not stored_tn:
                    log.warning("BINANCE_TESTNET=1 — ignoring persisted mainnet session; testnet only")
                stored_tn = True
            # A persisted session already knows its network. Probing mainnet first with testnet
            # keys failed every restart ("Invalid API-key"), burned startup weight and tripped the
            # book circuit breaker (new entries paused). Use BINANCE_FORCE_MAINNET to switch.
            elif force_mainnet and stored_tn:
                log.warning("BINANCE_FORCE_MAINNET=1 — ignoring persisted testnet session")
                stored_tn = False
            try:
                acct, err = await asyncio.to_thread(
                    _attempt_binance_login,
                    stored["api_key"],
                    stored["api_secret"],
                    stored_tn,
                )
                # Keys often work on only one network — try the other before giving up,
                # unless FORCE_MAINNET / TESTNET locks the network.
                if acct is None and _is_key_env_mismatch(err or ""):
                    alt_tn = not stored_tn
                    if force_mainnet and alt_tn:
                        log.error("mainnet keys required (BINANCE_FORCE_MAINNET=1) — not falling back to testnet")
                    elif force_testnet and not alt_tn:
                        log.error("BINANCE_TESTNET=1 — not falling back to mainnet")
                    else:
                        acct, err = await asyncio.to_thread(
                            _attempt_binance_login,
                            stored["api_key"],
                            stored["api_secret"],
                            alt_tn,
                        )
                        if acct is not None:
                            stored_tn = alt_tn
                            await asyncio.to_thread(
                                save_binance_session,
                                stored["api_key"],
                                stored["api_secret"],
                                stored_tn,
                            )
                            log.warning(
                                "persisted session auto-switched to %s (keys only valid there)",
                                "testnet" if stored_tn else "mainnet",
                            )
                if acct is not None:
                    await asyncio.to_thread(
                        save_binance_session,
                        stored["api_key"],
                        stored["api_secret"],
                        stored_tn,
                    )
                    log.info(
                        "Binance session restored from persisted credentials mode=%s",
                        "testnet" if stored_tn else "mainnet",
                    )
                    if bool(connector.cfg.testnet) != boot_tn:
                        await _restart_streams_for_mode("session_restore")
                    else:
                        # Listen key is account-bound — refresh user stream after login.
                        try:
                            await user_data_stream.stop()
                            await user_data_stream.start()
                        except Exception as e:
                            log.warning("user stream refresh: %s", e)
                    _flush_scanner_snapshot()
                    return
                log.warning(
                    "persisted Binance session invalid on preferred network: %s — keeping file for retry/fallback",
                    err,
                )
                # Do NOT clear_binance_session here — keys may only work on the other network.
            except Exception as e:
                log.warning("persisted session restore failed: %s", e)
        # Fall back to env keys when no persisted session
        env_key = os.environ.get("BINANCE_API_KEY", "").strip()
        env_secret = os.environ.get("BINANCE_API_SECRET", "").strip()
        if env_key and env_secret:
            prefer_tn = _env_testnet_default()
            force_testnet = prefer_tn or os.environ.get("BINANCE_FORCE_TESTNET", "").strip().lower() in (
                "1",
                "true",
                "yes",
                "on",
            )
            try:
                acct, err = await asyncio.to_thread(
                    _attempt_binance_login, env_key, env_secret, prefer_tn
                )
                if acct is None and _is_key_env_mismatch(err or "") and not force_testnet:
                    acct, err = await asyncio.to_thread(
                        _attempt_binance_login, env_key, env_secret, not prefer_tn
                    )
                    if acct is not None:
                        prefer_tn = not prefer_tn
                elif acct is None and force_testnet:
                    log.error("BINANCE_TESTNET=1 — env keys must be from testnet.binancefuture.com")
                if acct is not None:
                    await asyncio.to_thread(save_binance_session, env_key, env_secret, prefer_tn)
                    log.info(
                        "Binance session restored from env credentials mode=%s",
                        "testnet" if prefer_tn else "mainnet",
                    )
                    if bool(connector.cfg.testnet) != boot_tn:
                        await _restart_streams_for_mode("env_restore")
                    _flush_scanner_snapshot()
                elif err:
                    log.warning("env session restore failed: %s", err)
            except Exception as e:
                log.warning("env session restore failed: %s", e)

    async def startup_session_and_recovery() -> None:
        await restore_persisted_session()
        # A restart lands in a weight pause often (startup reads are heavy). Wait it out and
        # retry instead of skipping recovery until the next periodic reconcile.
        for attempt in range(3):
            try:
                # Never inherit a stuck close_all gate across process lifetime issues —
                # gate is in-memory, but release any accidental leftover after warm start.
                pair_gate.force_clear_close_gates("startup")
                snap = connector.status_snapshot(skip_ping=True, light=True)
                if snap.get("connected"):
                    log.info("scanner ready for execution (Binance session active)")
                    _flush_scanner_snapshot()
                    pos = connector.positions()
                    orders = connector.open_orders()
                    log.info("startup recovery: %s open positions, %s open orders", len(pos), len(orders))
                    # Adopt live positions the scanner has no memory of, otherwise an open
                    # SHORT stays on status Scanning and Long 1 / SHORT_TP never run again.
                    adopted = await asyncio.to_thread(
                        momentum_scanner.adopt_open_strategies_from_exchange
                    )
                    log.info("startup adopt: %s", adopted)
                    await asyncio.to_thread(momentum_scanner.reconcile_from_exchange)
                    pair_gate.release_stale_close_gates(lambda: connector.positions() or [])
                    _flush_scanner_snapshot()
            except Exception as e:
                wait = max(1.0, connector._weight_pause_left() + 1.0)
                log.warning("startup recovery attempt %s deferred %.0fs: %s", attempt + 1, wait, e)
                await asyncio.sleep(min(wait, 90.0))
                continue
            break

    asyncio.create_task(startup_session_and_recovery())
    log.info("Binance tick WebSocket stream started")
    yield
    await scanner_stream.stop()
    await tick_stream.stop()
    log.info("Binance tick WebSocket stream stopped")


app = FastAPI(
    title="Bilshenz Binance Bridge",
    version="1.2.1",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)

from starlette.middleware.base import BaseHTTPMiddleware


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cache-Control"] = "no-store"
        return response


class BridgeAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path.startswith("/ws/"):
            return await call_next(request)
        if (
            BRIDGE_TOKEN
            and path not in _PUBLIC_PATHS
            and not _is_public_quote(path)
            and not _bridge_token_ok(request)
        ):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        if path in _TRADE_PATHS:
            return await call_next(request)
        if path in _SENSITIVE_PATHS:
            key = _rate_limit_key(request)
            limit = 30 if path == "/api/order" else 20
            if not _rate_ok(key, limit, path=path):
                return JSONResponse({"detail": "rate limit exceeded"}, status_code=429)
        return await call_next(request)


app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(BridgeAuthMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.environ.get(
        "CORS_ORIGINS",
        "http://127.0.0.1:8791,http://localhost:8081,http://127.0.0.1:8081",
    ).split(","),
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "X-Bridge-Token"],
)

_PUBLIC_CACHE_TTL_SEC = float(os.environ.get("BINANCE_PUBLIC_CACHE_TTL", "45"))
_bars_cache: dict[tuple, tuple[float, list]] = {}


class LoginBody(BaseModel):
    api_key: str = Field(..., min_length=1, max_length=128)
    api_secret: str = Field(..., min_length=1, max_length=128)
    testnet: bool = False
    auto_detect_env: bool = True


_KEY_REFUSED = "API key refused:"


def _is_key_env_mismatch(err: str) -> bool:
    if (err or "").startswith(_KEY_REFUSED):
        return False  # policy refusal, not a testnet/mainnet mix-up — never retry on the other network
    return bool(re.search(r"invalid api-key|api-key format|signature|permissions|unauthorized", err or "", re.I))


def _login_error_detail(err: str, testnet: bool) -> str:
    msg = err or "Binance login failed"
    if msg.startswith(_KEY_REFUSED):
        return msg
    if testnet:
        if re.search(r"invalid api-key|api-key format|signature|permissions", msg, re.I):
            msg = (
                f"{msg} — create Futures API keys at testnet.binancefuture.com "
                "(enable Futures + Read; mainnet keys will not work on testnet)"
            )
        else:
            msg = f"{msg} (testnet mode — keys must be from testnet.binancefuture.com)"
    else:
        if re.search(r"invalid api-key|api-key format|signature|permissions", msg, re.I):
            msg = f"{msg} — use mainnet Futures keys from binance.com (testnet keys will not work on mainnet)"
        else:
            msg = f"{msg} (mainnet mode — ensure key is from binance.com, not testnet)"
    return msg


class OrderBody(BaseModel):
    symbol: str = Field(_DEFAULT_SYMBOL, max_length=20, pattern=r"^[A-Za-z0-9]+$")
    side: str = Field("BUY", pattern=r"^(BUY|SELL)$")
    volume: float = Field(0.001, ge=0.0001, le=50_000_000.0)
    # Do not use ge=0 here — strategy bugs can send negative TP/SL; we sanitize below.
    sl: float | None = None
    tp: float | None = None
    magic: int = Field(77002002, ge=0)
    # Optional — when set, skip bookTicker REST (app/WS already has price).
    reference_price: float | None = Field(None, gt=0)


class CloseBody(BaseModel):
    """Close position leg(s) on symbol."""
    symbol: str = Field(_DEFAULT_SYMBOL, max_length=20, pattern=r"^[A-Za-z0-9]+$")
    position_side: str | None = None
    volume: float | None = Field(None, gt=0)
    close_pair: bool = False
    close_operation_id: str | None = Field(None, max_length=64, pattern=r"^[A-Za-z0-9_\-:.]{8,64}$")


class MarginBody(BaseModel):
    symbol: str = Field(_DEFAULT_SYMBOL, max_length=20, pattern=r"^[A-Za-z0-9]+$")
    margin_type: str = Field("ISOLATED", pattern=r"^ISOLATED$")


@app.get("/ping")
def ping():
    # Liveness only — calling Binance here made every ping take ~1 s and burn request weight.
    return {"pong": True, "connected": bool(getattr(connector, "_connected", False))}


_latency_probe: dict[str, Any] = {"ms": None, "at": 0.0, "busy": False}


def _binance_latency_cached() -> float | None:
    """Last measured Binance round trip; refreshed in the background so diagnostics never wait."""
    if time.time() - _latency_probe["at"] > 10.0 and not _latency_probe["busy"]:
        _latency_probe["busy"] = True

        def _probe() -> None:
            try:
                t0 = time.perf_counter()
                ok = connector.ping()
                _latency_probe["ms"] = round((time.perf_counter() - t0) * 1000, 1) if ok else None
            finally:
                _latency_probe["at"] = time.time()
                _latency_probe["busy"] = False

        threading.Thread(target=_probe, daemon=True, name="latency-probe").start()
    return _latency_probe["ms"]


@app.get("/health")
def health():
    """Lightweight liveness — never block on positions / heavy Binance calls."""
    import shutil

    mode = "paper" if connector.cfg.paper else ("testnet" if connector.cfg.testnet else "live")
    connected = bool(getattr(connector, "_connected", False) and connector.cfg.api_key)
    if connector.cfg.paper:
        connected = True
    disk = shutil.disk_usage("/")
    mem: dict = {}
    try:
        import psutil  # optional

        vm = psutil.virtual_memory()
        mem = {
            "ram_used_mb": round(vm.used / 1024 / 1024),
            "ram_total_mb": round(vm.total / 1024 / 1024),
            "ram_pct": vm.percent,
        }
    except Exception:
        pass
    latency_ms = None
    # Never ping Binance on /health — used for fast URL discovery; latency lives in /api/diagnostics.
    # Never raise from stream/scanner status during 418 — UI labeled that as "WebSocket Unreachable".
    def _safe(label: str, fn):
        try:
            return fn()
        except Exception as e:
            log.warning("health %s: %s", label, e)
            return {"ok": False, "error": str(e)[:160]}

    return {
        "ok": True,
        "service": "bilshenz-binance-bridge",
        "env": _settings.env,
        "mode": mode,
        "connected": connected,
        "hedge_mode": None,
        "open_positions": None,
        "binance_latency_ms": latency_ms,
        "disk_free_gb": round(disk.free / 1024**3, 2),
        "memory": mem,
        "tick_stream": _safe("tick_stream", tick_stream.status),
        "scanner_stream": _safe("scanner_stream", scanner_stream.status),
        "user_data_stream": _safe("user_data_stream", user_data_stream.status),
        "scanner": _safe("scanner", momentum_scanner.status),
        # Never call connector.positions() here — a Binance 418 used to sleep 60–300s
        # inside /health and stall the whole bridge (WS reconnect felt frozen).
        "pair_isolation": _safe(
            "pair_isolation",
            lambda: pair_gate.status(
                momentum_scanner._global_active_symbol,
                connector.cached_positions,
            ),
        ),
        "rest_cool_s": round(connector.rest_cooling_left(), 1),
        # Phase 0 security state (no secrets): S3 session encryption, S4 last key check.
        "security": {**encryption_status(), "api_key_check": dict(_last_key_check)},
    }


@app.get("/health/ready")
def health_ready():
    """Readiness — process up. Does not call Binance REST."""
    connected = bool(getattr(connector, "_connected", False) and connector.cfg.api_key) or bool(
        connector.cfg.paper
    )
    cool = round(connector.rest_cooling_left(), 1)
    checks = {
        "api": True,
        "connector_ready": connected or bool(connector.cfg.api_key) or bool(connector.cfg.paper),
        "tick_ws": bool(tick_stream.status().get("ws_connected")),
        "rest_cool_s": cool,
    }
    ready = bool(checks["api"] and checks["connector_ready"] and cool <= 120)
    return {"ok": ready, "ready": ready, "checks": checks}


@app.get("/api/diagnostics")
def api_diagnostics():
    """Live diagnostics for monitoring dashboard."""
    import shutil

    mem: dict[str, Any] = {}
    cpu_pct = None
    try:
        import psutil

        vm = psutil.virtual_memory()
        mem = {
            "ram_used_mb": round(vm.used / 1024 / 1024),
            "ram_total_mb": round(vm.total / 1024 / 1024),
            "ram_pct": vm.percent,
        }
        cpu_pct = psutil.cpu_percent(interval=None)  # since the previous call; never blocks
    except Exception:
        pass
    binance_latency_ms = _binance_latency_cached()
    disk = shutil.disk_usage("/")

    def _safe(label: str, fn):
        try:
            return fn()
        except Exception as e:
            log.warning("diagnostics %s: %s", label, e)
            return {"ok": False, "error": str(e)[:160]}

    sc = _safe("scanner", momentum_scanner.status)
    return {
        "ok": True,
        "ts": int(time.time() * 1000),
        "binance_latency_ms": binance_latency_ms,
        "cpu_pct": cpu_pct,
        "memory": mem,
        "disk_free_gb": round(disk.free / 1024**3, 2),
        "tick_stream": _safe("tick_stream", tick_stream.status),
        "scanner_stream": _safe("scanner_stream", scanner_stream.status),
        "user_data_stream": _safe("user_data_stream", user_data_stream.status),
        # Cached book only — live positions() raises PositionsUnavailable during 418.
        "pair_isolation": _safe(
            "pair_isolation",
            lambda: pair_gate.status(
                momentum_scanner._global_active_symbol,
                connector.cached_positions,
            ),
        ),
        "execution": {
            "last_latency_ms": sc.get("last_exec_latency_ms") if isinstance(sc, dict) else None,
            "recent_latencies": momentum_scanner.engine.latency_stats()[:8],
            "events": momentum_scanner.engine.events()[:8],
        },
        "scanner": sc,
        "connected": bool(getattr(connector, "_connected", False) and connector.cfg.api_key),
        "rest_cool_s": round(connector.rest_cooling_left(), 1),
    }


@app.get("/api/scanner/snapshot")
def api_scanner_snapshot():
    global _scanner_payload
    if _scanner_payload:
        return {"ok": True, **_scanner_payload}
    payload = momentum_scanner.full_snapshot()
    _scanner_payload = payload
    return {"ok": True, **payload}


class ScannerCloseBody(BaseModel):
    symbol: str = Field(..., min_length=3, max_length=20, pattern=r"^[A-Za-z0-9]+$")


class ScannerExecBody(BaseModel):
    enabled: bool = True


class ScannerRiskBody(BaseModel):
    # Sep 23–25 lock: only $100 is accepted; other values are coerced server-side.
    partition_usd: float = Field(100, gt=0, le=1_000_000)
    short_pct: float = Field(50, gt=0, le=100)
    long1_pct: float = Field(40, gt=0, le=100)
    long2_pct: float = Field(40, gt=0, le=100)


@app.post("/api/scanner/close")
def api_scanner_close(body: ScannerCloseBody):
    return momentum_scanner.close_strategy(body.symbol.upper())


@app.post("/api/scanner/exec")
def api_scanner_exec(body: ScannerExecBody | None = None):
    """Arm or halt scanner entries. Emergency stop from the app sets enabled=false."""
    if body is not None:
        momentum_scanner.set_exec_enabled(body.enabled)
    st = momentum_scanner.status()
    return {
        "ok": True,
        "exec_enabled": st.get("exec_enabled"),
        "can_execute": st.get("can_execute"),
        "exec_block": st.get("exec_block"),
        "user_exec_halted": st.get("user_exec_halted"),
        "env_controlled": st.get("exec_env_controlled"),
    }


@app.post("/api/scanner/risk")
def api_scanner_risk(body: ScannerRiskBody):
    # Always pin $100 — mainnet/testnet login and phone UI cannot change it.
    result = momentum_scanner.set_risk_config(
        partition_usd=100.0,
        short_pct=body.short_pct,
        long1_pct=body.long1_pct,
        long2_pct=body.long2_pct,
    )
    if not result.get("ok", True):
        raise HTTPException(status_code=409, detail=result)
    st = momentum_scanner.status()
    return {
        "ok": True,
        "partition_usd": st.get("partition_usd"),
        "short_partition_pct": st.get("short_partition_pct"),
        "long1_partition_pct": st.get("long1_partition_pct"),
        "long2_partition_pct": st.get("long2_partition_pct"),
        "risk_locked": st.get("risk_locked"),
        "partition_usd_locked": True,
    }


@app.websocket("/ws/scanner")
async def ws_scanner(websocket: WebSocket):
    if not _ws_token_ok(websocket):
        await websocket.close(code=4401, reason="unauthorized")
        return
    try:
        await scanner_stream.serve_client(websocket)
    except WebSocketDisconnect:
        pass


_last_key_check: dict[str, Any] = {}


def _refuse_unsafe_key(testnet: bool) -> str | None:
    """S4: a mainnet key with withdrawals on (or unverifiable) is disconnected before any use."""
    global _last_key_check
    res = check_api_key(connector_fetcher(connector), testnet=testnet, paper=bool(connector.cfg.paper))
    _last_key_check = res.as_dict()
    if res.ok:
        return None
    log.error("%s %s", _KEY_REFUSED, res.reason)
    connector.configure("", "", testnet)
    connector._connected = False
    return f"{_KEY_REFUSED} {res.reason}"


def _attempt_binance_login(api_key: str, api_secret: str, testnet: bool) -> tuple[dict[str, Any] | None, str | None]:
    t0 = time.perf_counter()
    key = (api_key or "").strip()
    secret = (api_secret or "").strip()
    # Explicit Connect/Retry must be allowed to probe — clear stale cool first.
    connector.clear_rest_cool()
    # Already live with the same keys: return soft success without another REST hit
    # when Binance is still rate-limiting the VPS IP.
    same_keys = (
        connector.cfg.api_key == key
        and connector.cfg.api_secret == secret
        and bool(connector.cfg.testnet) == bool(testnet)
        and connector._connected
    )
    if same_keys:
        cached = None
        try:
            cached = connector.account_info_light()
        except Exception as e:
            msg = str(e)
            if "cooling" in msg.lower() or "418" in msg or "429" in msg:
                log.info("login soft-ok during REST cool (session already live)")
                return {
                    "login": (key[:8] + "…") if key else "",
                    "server": "testnet" if testnet else "mainnet",
                    "balance": None,
                    "equity": None,
                    "margin": None,
                    "margin_free": None,
                    "profit": None,
                    "currency": "USDT",
                    "trade_allowed": True,
                    "leverage": int(connector.cfg.leverage),
                    "margin_type": connector.cfg.margin_type,
                }, None
            log.warning("login re-verify failed: %s", e)
        if cached is not None:
            return cached, None

    connector.cfg.paper = False
    connector.configure(key, secret, testnet)
    try:
        acct = connector.account_info_light()
        connector._connected = acct is not None
        if acct is not None:
            refused = _refuse_unsafe_key(testnet)
            if refused:
                return None, refused
            momentum_scanner.invalidate_session_cache()
            log.info(
                "login ok env=%s latency_ms=%.0f bal=%s",
                "testnet" if testnet else "mainnet",
                (time.perf_counter() - t0) * 1000,
                (acct or {}).get("balance"),
            )
        return acct, None
    except Exception as e:
        msg = str(e)
        # Keep prior session if re-login hits cool/ban mid-flight with same keys.
        if same_keys or (
            connector.cfg.api_key == key
            and connector.cfg.api_secret == secret
            and ("cooling" in msg.lower() or "418" in msg)
        ):
            connector._connected = True
            log.info("login kept live session despite REST cool: %s", msg)
            return {
                "login": (key[:8] + "…") if key else "",
                "server": "testnet" if testnet else "mainnet",
                "currency": "USDT",
                "trade_allowed": True,
                "leverage": int(connector.cfg.leverage),
                "margin_type": connector.cfg.margin_type,
            }, None
        connector._connected = False
        log.warning(
            "login failed env=%s latency_ms=%.0f err=%s",
            "testnet" if testnet else "mainnet",
            (time.perf_counter() - t0) * 1000,
            e,
        )
        return None, str(e)


_login_stream_refresh_task: asyncio.Task | None = None


async def _post_login_stream_refresh(mode_changed: bool) -> None:
    """WS / listenKey refresh must never block the /api/login HTTP response."""
    try:
        if mode_changed:
            await _restart_streams_for_mode("login")
        else:
            await user_data_stream.stop()
            await user_data_stream.start()
    except Exception as e:
        log.warning("post-login stream refresh: %s", e)


@app.post("/api/login")
async def api_login(body: LoginBody):
    """Fast login — time sync + account verify; auto-detects testnet vs mainnet when enabled."""
    global _login_stream_refresh_task
    t0 = time.perf_counter()
    prev_tn = bool(connector.cfg.testnet)
    prev_key = connector.cfg.api_key or ""
    prev_secret = connector.cfg.api_secret or ""
    resolved_testnet = bool(body.testnet)
    auto_detected = False
    allow_auto = bool(body.auto_detect_env)
    key = (body.api_key or "").strip()
    secret = (body.api_secret or "").strip()
    log.info(
        "login attempt key=%s… testnet=%s auto_detect=%s",
        key[:6],
        resolved_testnet,
        allow_auto,
    )
    acct, err = await asyncio.to_thread(
        _attempt_binance_login, key, secret, resolved_testnet
    )

    if acct is None and allow_auto and _is_key_env_mismatch(err or ""):
        alt_acct, alt_err = await asyncio.to_thread(
            _attempt_binance_login, key, secret, not resolved_testnet
        )
        if alt_acct is not None:
            acct = alt_acct
            resolved_testnet = not resolved_testnet
            auto_detected = True
        else:
            err = alt_err or err

    if acct is None:
        raise HTTPException(
            status_code=401,
            detail=_login_error_detail(err or "Binance login failed", resolved_testnet),
        )

    threading.Thread(target=connector.warm_order_cache, daemon=True).start()
    threading.Thread(
        target=save_binance_session,
        args=(key, secret, resolved_testnet),
        daemon=True,
    ).start()

    mode_changed = resolved_testnet != prev_tn
    same_session = (
        prev_key == key
        and prev_secret == secret
        and not mode_changed
        and bool(prev_key)
    )
    # Never await stream stop/start here — listenKey DELETE + WS reopen was taking
    # 20–70s and aborting the phone client (35s timeout → CONNECTION FAILED).
    if not same_session:
        if _login_stream_refresh_task and not _login_stream_refresh_task.done():
            _login_stream_refresh_task.cancel()
        _login_stream_refresh_task = asyncio.create_task(
            _post_login_stream_refresh(mode_changed)
        )

    def _post_login_seed() -> None:
        try:
            hot = [
                c.symbol
                for c in momentum_scanner._coins.values()
                if c.active() or abs(c.pct_24h) >= 3.0 or c.best_pct >= 1.0
            ][:40]
            momentum_scanner.seed_history_from_klines(hot or None)
        except Exception as e:
            log.warning("post-login seed: %s", e)
        _flush_scanner_snapshot()

    threading.Thread(target=_post_login_seed, daemon=True).start()
    _flush_scanner_snapshot()
    st = momentum_scanner.status()
    log.info(
        "login success total_ms=%.0f can_execute=%s block=%s mode=%s auto=%s bg_stream=%s",
        (time.perf_counter() - t0) * 1000,
        st.get("can_execute"),
        st.get("exec_block"),
        "testnet" if resolved_testnet else "live",
        auto_detected,
        not same_session,
    )
    return {
        "ok": True,
        "account": acct,
        "mode": "testnet" if resolved_testnet else "live",
        "testnet": resolved_testnet,
        "auto_detected": auto_detected,
        "exec_enabled": st.get("exec_enabled"),
        "can_execute": st.get("can_execute"),
        "exec_block": st.get("exec_block"),
    }


@app.post("/api/attach")
def api_attach():
    """Use env-configured credentials (no body). Paper mode uses simulated account when BINANCE_PAPER=1."""
    connector.cfg.paper = _truthy(os.environ.get("BINANCE_PAPER", "0"))
    connector.configure(
        os.environ.get("BINANCE_API_KEY", ""),
        os.environ.get("BINANCE_API_SECRET", ""),
        connector.cfg.testnet,
    )
    snap = connector.status_snapshot()
    if not snap.get("connected"):
        raise HTTPException(
            status_code=401,
            detail="Binance not configured — set BINANCE_API_KEY/SECRET or POST /api/login",
        )
    refused = _refuse_unsafe_key(bool(connector.cfg.testnet))
    if refused:
        raise HTTPException(status_code=401, detail=refused)
    st = momentum_scanner.status()
    _flush_scanner_snapshot()
    return {
        "ok": True,
        "account": snap.get("account"),
        "mode": snap.get("mode", "env"),
        "exec_enabled": st.get("exec_enabled"),
        "can_execute": st.get("can_execute"),
        "exec_block": st.get("exec_block"),
    }


@app.post("/api/logout")
def api_logout():
    prev_testnet = connector.cfg.testnet
    connector.cfg.paper = _truthy(os.environ.get("BINANCE_PAPER", "0"))
    connector.configure("", "", prev_testnet)
    connector._connected = False
    clear_binance_session()
    momentum_scanner.invalidate_session_cache()
    _flush_scanner_snapshot()
    return {"ok": True}


@app.get("/api/symbols")
def api_symbols(refresh: bool = False):
    """All TRADING USDT-M perpetual symbols from Binance exchangeInfo."""
    try:
        syms = connector.list_usdt_perpetual_symbols() if not refresh else connector.list_usdt_perpetual_symbols()
        return {"ok": True, "symbols": syms, "count": len(syms)}
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e)[:200]) from e


@app.get("/api/symbols/{symbol}/validate")
def api_validate_symbol(symbol: str):
    sym = symbol.upper().strip()
    if not sym.endswith("USDT"):
        return {"ok": False, "symbol": sym, "valid": False, "reason": "not_usdt_quote"}
    try:
        eligible = connector.list_usdt_perpetual_symbols()
        valid = sym in eligible
        return {
            "ok": True,
            "symbol": sym,
            "valid": valid,
            "reason": None if valid else "not_listed_or_not_trading",
        }
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e)[:200]) from e


@app.get("/api/ready")
def api_ready():
    """Cheap connected probe — no Binance REST (desk connect checks / order preflight)."""
    connected = bool(getattr(connector, "_connected", False) and connector.cfg.api_key)
    return {
        "ok": True,
        "connected": connected,
        "testnet": bool(connector.cfg.testnet),
        "mode": "paper" if connector.cfg.paper else ("testnet" if connector.cfg.testnet else "live"),
    }


@app.get("/api/status")
def api_status():
    snap = connector.status_snapshot(skip_ping=connector._connected, light=connector._connected)
    # During REST cool-down / transient Binance errors, keep connected=true when
    # session keys are loaded — forward-bot otherwise idles forever.
    if connector.cfg.api_key and connector.cfg.api_secret:
        if connector._connected or snap.get("mode") not in ("unconfigured", None):
            snap["connected"] = True
            snap.setdefault("mode", "testnet" if connector.cfg.testnet else "live")
            snap.setdefault("testnet", connector.cfg.testnet)
            if not snap.get("account"):
                snap["account"] = {
                    "trade_allowed": True,
                    "server": "testnet" if connector.cfg.testnet else "mainnet",
                    "currency": "USDT",
                }
    # Testnet status reads /balance (no UPNL), so floating sat at 0 with a short open. Take it from
    # the same open-position rows /api/positions serves, so Home and Positions always agree.
    acct_view = snap.get("account")
    if connector.cfg.testnet and isinstance(acct_view, dict) and acct_view.get("balance") is not None:
        try:
            legs = _live_mark_overlay(connector.cached_positions() or [])
            if legs:
                upnl = round(sum(float(p.get("profit") or 0) for p in legs), 8)
                acct_view = dict(acct_view)
                acct_view["profit"] = upnl
                acct_view["equity"] = float(acct_view["balance"]) + upnl
                snap["account"] = acct_view
        except Exception as e:
            log.debug("status upnl overlay: %s", e)
    # Keep exec margin cache warm from status polls so manual taps skip account REST.
    try:
        acct = snap.get("account") or {}
        free = acct.get("margin_free")
        if free is not None and hasattr(momentum_scanner, "engine") and momentum_scanner.engine:
            momentum_scanner.engine.warm_margin_cache(float(free))
    except Exception:
        pass
    st = momentum_scanner.status()
    cool = connector.rest_cooling_left()
    link_health = "CONNECTED"
    if not snap.get("connected"):
        link_health = "DISCONNECTED"
    elif cool > 0.5:
        link_health = "DEGRADED"
    elif snap.get("error"):
        link_health = "DEGRADED"
    return {
        **snap,
        "trade_allowed": True if snap.get("connected") else False,
        "exec_enabled": st.get("exec_enabled"),
        "can_execute": st.get("can_execute"),
        "exec_block": st.get("exec_block"),
        "rest_cool_s": round(cool, 1),
        "link_health": link_health,
        "tick_stream": tick_stream.status(),
        "user_data_stream": user_data_stream.status(),
    }


@app.get("/api/symbol/{symbol}")
def api_resolve_symbol(symbol: str, pip_size: float = 0.1):
    try:
        spec = connector.symbol_spec(symbol, pip_size=pip_size)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return {"requested": symbol, "resolved": spec["symbol"], **spec}


@app.get("/api/bars/{symbol}")
def api_bars(symbol: str, count: int = 320, from_ms: int | None = None, to_ms: int | None = None):
    sym = symbol.upper()
    cache_key = (sym, int(count), from_ms, to_ms)
    now = time.time()
    cached = _bars_cache.get(cache_key)
    weight_left = 0.0
    try:
        weight_left = float(connector._weight_pause_left() or 0.0)
    except Exception:
        weight_left = 0.0
    # Sep quiet rein: never stampede klines during a weight pause — serve cache or 503.
    if weight_left > 0.05:
        if cached:
            bars = cached[1]
        else:
            raise HTTPException(
                status_code=503,
                detail=f"Binance REST cooling (weight) {weight_left:.0f}s — bars paused",
            )
    elif cached and now - cached[0] < _PUBLIC_CACHE_TTL_SEC:
        bars = cached[1]
    else:
        try:
            if from_ms is not None and to_ms is not None:
                bars = connector.bars_m30_range(symbol, from_ms, to_ms)
            else:
                bars = connector.bars_m30(symbol, count)
        except RuntimeError as e:
            log.warning("bars %s count=%s: %s", sym, count, e)
            raise HTTPException(status_code=503, detail=str(e)) from e
        except Exception as e:
            log.exception("bars %s count=%s", sym, count)
            raise HTTPException(status_code=503, detail=f"Bars fetch failed: {e}") from e
        if bars:
            _bars_cache[cache_key] = (now, bars)
    if not bars:
        raise HTTPException(status_code=503, detail="No bars — check symbol or Binance API reachability")
    if connector.cfg.paper and bars:
        from paper_simulator import paper_store

        last = bars[-1]
        paper_store.set_tick(symbol, last["c"] - 0.05, last["c"] + 0.05)
    return {"symbol": symbol.upper(), "timeframe": "M30", "bars": bars}


@app.get("/api/tick/{symbol}")
def api_tick(symbol: str):
    sym = symbol.upper()
    tick_stream.subscribe_symbol(sym)
    ws_tick = tick_stream.get_tick(sym, max_age_sec=30.0)
    if ws_tick:
        if connector.cfg.paper:
            from paper_simulator import paper_store

            paper_store.set_tick(symbol, ws_tick["bid"], ws_tick["ask"])
        return ws_tick
    t = connector.tick(symbol)
    if t is None:
        raise HTTPException(status_code=503, detail="No tick")
    if connector.cfg.paper:
        from paper_simulator import paper_store

        paper_store.set_tick(symbol, t["bid"], t["ask"])
    return t


@app.websocket("/ws/tick/{symbol}")
async def ws_tick(websocket: WebSocket, symbol: str):
    if not _ws_token_ok(websocket):
        await websocket.close(code=4401, reason="unauthorized")
        return
    try:
        await tick_stream.serve_client(websocket, symbol)
    except WebSocketDisconnect:
        pass


def _live_mark_overlay(pos: list[dict]) -> list[dict]:
    """Paint each open leg with Binance's own mark price (1s stream, zero REST weight).

    The cached book (sticky between account reads, to stay under testnet weight limits)
    froze unrealized PnL for minutes while Binance moved on. Mark + mark-based PnL make the
    app match the Binance position screen. Bot TP/SL levels are attached for display.
    """
    import momentum_scanner as ms

    out: list[dict] = []
    for p in pos or []:
        q = dict(p)
        sym = str(q.get("symbol") or "").upper()
        if sym:
            tick_stream.subscribe_symbol(sym)
            mark = tick_stream.get_mark(sym)
            entry = float(q.get("price_open") or 0)
            vol = float(q.get("volume") or 0)
            short = str(q.get("positionSide") or q.get("leg") or "").upper() == "SHORT" or q.get("type") == "SELL"
            if mark and entry > 0 and vol > 0:
                q["markPrice"] = mark
                q["price_current"] = mark
                q["profit"] = round(((entry - mark) if short else (mark - entry)) * vol, 6)
                q["mark_live"] = True
            if short and entry > 0 and not float(q.get("tp") or 0) and not float(q.get("sl") or 0):
                q["tp"] = round(entry * (1 - float(ms.SHORT_TP_PCT) / 100.0), 10)
                q["sl"] = round(entry * (1 + float(ms.PAIR_INVALIDATION_PCT) / 100.0), 10)
        out.append(q)
    return out


@app.get("/api/positions")
def api_positions(symbol: str | None = None):
    cool = connector.rest_cooling_left()
    try:
        pos = _live_mark_overlay(connector.positions(symbol))
        # During cool, connector may serve last-good without raising — flag for UI.
        stale = cool > 0.5
        return {
            "ok": True,
            "positions": pos,
            "stale": stale,
            "rest_cool_s": round(cool, 1),
        }
    except Exception as e:
        log.warning("api_positions: %s", e)
        sticky = connector.last_good_positions()
        if symbol:
            sym_u = symbol.upper()
            sticky = [p for p in sticky if str(p.get("symbol") or "").upper() == sym_u]
        sticky = _live_mark_overlay(sticky)
        return {
            "ok": False,
            "positions": sticky,
            "stale": bool(sticky),
            "rest_cool_s": round(cool, 1),
            "error": str(e)[:200],
        }


@app.post("/api/order")
def api_order(body: OrderBody):
    """Fast manual desk order — BUY or SELL. Minimize REST before MARKET fill ACK."""
    t_api = time.perf_counter()
    if os.environ.get("FORWARD_DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on"):
        raise HTTPException(status_code=403, detail={"ok": False, "error": "FORWARD_DRY_RUN", "dry_run": True})
    sym = body.symbol.upper()
    side_u = body.side.upper()

    # Fail closed on unconfirmed book — never treat sticky/[] as flat while another pair may live.
    def _manual_gate_positions():
        try:
            return momentum_scanner._exchange_positions_for_gate()
        except PositionsUnavailable as e:
            raise HTTPException(
                status_code=503,
                detail={"ok": False, "error": "positions_unavailable", "detail": str(e), "retryable": True},
            ) from e

    ok_iso, iso_reason = pair_gate.can_open(
        sym,
        momentum_scanner._global_active_symbol,
        _manual_gate_positions,
    )
    if not ok_iso:
        raise HTTPException(status_code=400, detail={"ok": False, "error": iso_reason})
    if pair_gate.is_close_pending(sym):
        raise HTTPException(status_code=409, detail={"ok": False, "error": "close_pending"})
    # Manual BUY is risk-increasing recovery — require a live SHORT (no orphan longs).
    if side_u == "BUY":
        try:
            short_qty = float(getattr(connector, "exchange_short_qty", lambda _s: 0)(sym) or 0)
        except PositionsUnavailable as e:
            raise HTTPException(
                status_code=503,
                detail={"ok": False, "error": "positions_unavailable", "detail": str(e), "retryable": True},
            ) from e
        except Exception as e:
            raise HTTPException(
                status_code=503,
                detail={"ok": False, "error": "short_qty_unavailable", "detail": str(e)[:160]},
            ) from e
        if short_qty <= 1e-12:
            raise HTTPException(
                status_code=400,
                detail={"ok": False, "error": "manual_buy_requires_open_short"},
            )

    # Reference price: client → WS tick → scanner last → REST bookTicker (slow path).
    ref = float(body.reference_price or 0)
    if ref <= 0:
        try:
            tick_stream.subscribe_symbol(sym)
            ws_tick = tick_stream.get_tick(sym, max_age_sec=5.0)
            if ws_tick:
                ref = float(ws_tick["ask"] if side_u == "BUY" else ws_tick["bid"])
        except Exception:
            pass
    if ref <= 0:
        coin = momentum_scanner._coins.get(sym)
        if coin and coin.price > 0:
            ref = float(coin.price)
    if ref <= 0:
        tick = connector.book_ticker(sym)
        if not tick:
            raise HTTPException(status_code=400, detail={"ok": False, "error": f"no tick for {sym}"})
        ref = tick["ask"] if side_u == "BUY" else tick["bid"]

    # Sanitize SL/TP: drop non-positive or wrong-side levels (forward bot sent tp=-1.35).
    sl = float(body.sl) if body.sl is not None and float(body.sl) > 0 else None
    tp = float(body.tp) if body.tp is not None and float(body.tp) > 0 else None
    if sl is not None and ref > 0:
        if side_u == "BUY" and sl >= ref:
            sl = None
        elif side_u == "SELL" and sl <= ref:
            sl = None
    if tp is not None and ref > 0:
        if side_u == "BUY" and tp <= ref:
            tp = None
        elif side_u == "SELL" and tp >= ref:
            tp = None

    now_ms = int(time.time() * 1000)
    req_qty = float(body.volume)
    qty, rejected = momentum_scanner.clamp_manual_open_qty(sym, side_u, float(ref), req_qty)
    if rejected:
        raise HTTPException(
            status_code=400,
            detail={
                "ok": False,
                "error": "manual_qty_exceeds_locked_partition",
                "max_qty": qty,
                "requested": req_qty,
                "partition_usd": 100.0,
            },
        )
    # Unique id every tap — old MANUAL_sym_side_magic blocked all re-orders as duplicates.
    signal = ExecutionSignal(
        symbol=sym,
        side=side_u,
        quantity=float(qty),
        reference_price=float(ref),
        leverage=SHORT_LEVERAGE,
        magic=int(body.magic),
        leg="MANUAL",
        sl=sl,
        tp=tp,
        signal_id=f"MANUAL_{sym}_{side_u}_{body.magic}_{now_ms}",
        signal_ts_ms=now_ms,
        margin_type="ISOLATED",
    )
    r = momentum_scanner.engine.execute(signal, manual=True)
    if not r.ok:
        raise HTTPException(
            status_code=400,
            detail={
                "ok": False,
                "error": r.error,
                "stage": r.stage,
                "binance_code": r.binance_code,
                "latency_ms": r.latency_ms,
            },
        )
    pair_gate.record_order(
        symbol=sym,
        side=side_u,
        order_id=r.order_id,
        latency_ms=r.latency_ms,
        source="manual",
    )

    def _bg_after_manual_order() -> None:
        try:
            connector.invalidate_positions_cache()
            connector.positions(force=True)
        except Exception:
            pass

    threading.Thread(target=_bg_after_manual_order, daemon=True, name="manual-pos-refresh").start()
    api_ms = round((time.perf_counter() - t_api) * 1000, 1)
    return {
        "ok": True,
        "symbol": sym,
        "side": side_u,
        "quantity": body.volume,
        "fill_price": r.fill_price,
        "order_id": r.order_id,
        "client_order_id": r.client_order_id,
        "latency_ms": r.latency_ms,
        "api_latency_ms": api_ms,
        "signal_to_ack_ms": r.signal_to_ack_ms,
        "broker": "binance",
    }


def _force_positions_or_503(symbol: str | None = None):
    """force=True position read — 429/cool is NOT flat (never invent empty book)."""
    try:
        if symbol:
            return connector.positions(symbol, force=True)
        return connector.positions(force=True)
    except PositionsUnavailable as e:
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "error": "positions_unavailable",
                "detail": str(e),
                "retryable": True,
            },
        ) from e


@app.post("/api/close")
def api_close(body: CloseBody):
    if os.environ.get("FORWARD_DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on"):
        raise HTTPException(status_code=403, detail={"ok": False, "error": "FORWARD_DRY_RUN", "dry_run": True})
    sym = body.symbol.upper()
    op_id = (body.close_operation_id or "").strip() or f"close-{sym}-{uuid.uuid4().hex[:16]}"
    cached = _close_op_begin(op_id)
    if cached is not None:
        log.info("close idempotent replay op=%s symbol=%s", op_id, sym)
        return {**cached, "close_operation_id": op_id, "idempotent_replay": True}

    t0 = time.perf_counter()
    # Manual close is emergency — never refuse solely because of our REST cool timer.
    try:
        connector._wait_or_clear_cool_for_close()
    except Exception as e:
        log.warning("close cool wait: %s", e)
    pair_gate.begin_close(sym)
    r: dict[str, Any] = {"ok": False, "broker": "binance"}
    try:
        if body.close_pair:
            coin = momentum_scanner._coins.get(sym)
            if coin and (coin.short or coin.long1 or coin.long2):
                r = momentum_scanner.close_strategy(sym)
            else:
                r = connector.close_position(sym, None)
            # If scanner path left a hedge leg, force-flatten remaining exchange legs.
            if r.get("ok"):
                leftover = _force_positions_or_503(sym)
                if leftover:
                    log.warning("close_pair %s leftover after strategy close — forcing flatten", sym)
                    r2 = connector.close_position(sym, None)
                    if r2.get("closed"):
                        merged = list(r.get("closed") or []) + list(r2.get("closed") or [])
                        r = {**r2, "closed": merged, "ok": bool(r2.get("ok"))}
            if not r.get("ok"):
                err = r.get("error") or "close_failed"
                # Already flat on exchange — reconcile sticky state as success.
                if r.get("already_flat") or err in ("nothing_to_close", "no_position"):
                    connector.apply_symbol_positions_snapshot(sym, [])
                    r = {
                        "ok": True,
                        "closed": [],
                        "verified_flat": True,
                        "remaining": [],
                        "reconciled_already_flat": True,
                        "broker": "binance",
                    }
                else:
                    raise HTTPException(status_code=400, detail={"ok": False, "error": err, **r})
        elif body.position_side:
            r = momentum_scanner.close_leg_manual(sym, body.position_side, body.volume)
            if not r.get("ok"):
                err = r.get("error") or "close_failed"
                if r.get("already_flat") or str(err).startswith("no_"):
                    # Exchange already flat for this leg — treat as closed + reconcile.
                    left = _force_positions_or_503(sym)
                    connector.apply_symbol_positions_snapshot(sym, left)
                    r = {
                        "ok": True,
                        "closed": [],
                        "verified_flat": len(left) == 0,
                        "remaining": left,
                        "reconciled_already_flat": True,
                        "position_side": body.position_side,
                        "broker": "binance",
                    }
                else:
                    raise HTTPException(status_code=400, detail={"ok": False, "error": err, **r})
        else:
            positions = _force_positions_or_503(sym)
            if len(positions) > 1:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "ok": False,
                        "error": "multiple_legs_open",
                        "detail": "Specify position_side (SHORT/LONG) or close_pair=true",
                        "legs": [
                            {"position_side": p.get("positionSide"), "type": p.get("type"), "volume": p.get("volume")}
                            for p in positions
                        ],
                    },
                )
            if len(positions) == 1:
                ps = str(positions[0].get("positionSide") or ("SHORT" if positions[0].get("type") == "SELL" else "LONG"))
                r = momentum_scanner.close_leg_manual(sym, ps, body.volume)
            else:
                r = connector.close_position(sym, None)
            if not r.get("ok"):
                err = r.get("error") or "close_failed"
                if r.get("already_flat") or err in ("nothing_to_close", "no_position"):
                    connector.apply_symbol_positions_snapshot(sym, [])
                    r = {
                        "ok": True,
                        "closed": [],
                        "verified_flat": True,
                        "remaining": [],
                        "reconciled_already_flat": True,
                        "broker": "binance",
                    }
                else:
                    raise HTTPException(status_code=400, detail={"ok": False, "error": err, **r})

        # Verify exchange state before telling the client CLOSED.
        # Symbol read only — a weight pause must not turn a filled close into CLOSE_FAILED.
        try:
            with connector.closing_book():
                remaining = connector.positions(sym, force=True, bypass_rest_cool=True)
        except PositionsUnavailable as e:
            log.warning("close verify positions unavailable %s: %s — not inventing flat", sym, e)
            remaining = None
        except Exception as e:
            log.warning("close verify positions %s: %s", sym, e)
            remaining = None
        if remaining is not None:
            if body.close_pair or not body.position_side:
                target_left = remaining
            else:
                ps = str(body.position_side).upper()
                target_left = [
                    p
                    for p in remaining
                    if str(p.get("positionSide") or "").upper() == ps
                    or (
                        ps == "SHORT"
                        and str(p.get("type", "")).upper() == "SELL"
                        and str(p.get("positionSide") or "SHORT").upper() != "LONG"
                    )
                    or (ps == "LONG" and str(p.get("type", "")).upper() == "BUY")
                ]
            # SHORT manual close flattens the pair — expect symbol flat.
            if body.position_side and str(body.position_side).upper() == "SHORT":
                target_left = remaining
            r["remaining"] = [
                {
                    "position_side": p.get("positionSide"),
                    "type": p.get("type"),
                    "volume": p.get("volume"),
                }
                for p in (remaining or [])
            ]
            r["verified_flat"] = len(target_left) == 0
            if target_left and not r.get("reconciled_already_flat"):
                # Residual live — never advertise success / CLOSED.
                r["ok"] = False
                r["status"] = "CLOSE_PENDING_VERIFY"
                r["close_pending"] = True
                r["error"] = r.get("error") or "partial_close_remaining_legs"
                log.warning(
                    "CLOSE_PENDING_VERIFY op=%s symbol=%s side=%s remaining=%s",
                    op_id,
                    sym,
                    body.position_side,
                    r["remaining"],
                )
            else:
                r["status"] = "CLOSED"
                r["verified_flat"] = True
        else:
            # Unconfirmed book ≠ success.
            r["ok"] = False
            r["status"] = "CLOSING"
            r["verify_error"] = "position_query_failed"
            r["error"] = r.get("error") or "position_query_failed"

        connector.invalidate_positions_cache()
        if r.get("ok") and r.get("closed"):
            try:
                connector.remember_close_deals(list(r.get("closed") or []))
            except Exception as e:
                log.warning("remember_close_deals: %s", e)
            # Echo sticky history head so the app can paint Trade history immediately.
            head = list(getattr(connector, "_last_good_deals", None) or [])[:30]
            if head:
                r["deals_head"] = head
        latency_ms = round((time.perf_counter() - t0) * 1000, 1)
        r["latency_ms"] = r.get("latency_ms") or latency_ms
        r["close_operation_id"] = op_id
        r["timing"] = {
            "server_received_ms": round(t0 * 1000),
            "total_close_latency_ms": latency_ms,
            "exchange_latency_ms": r.get("latency_ms"),
            "status": r.get("status"),
            "verified_flat": r.get("verified_flat"),
        }
        order_id = (r.get("closed") or [{}])[0].get("order") if r.get("closed") else r.get("order")
        verified = bool(r.get("verified_flat")) and bool(r.get("ok")) and r.get("status") == "CLOSED"
        if verified:
            log.info(
                "CLOSE_OK op=%s symbol=%s side=%s close_pair=%s order=%s latency_ms=%s total_ms=%s status=%s verified_flat=%s",
                op_id,
                sym,
                body.position_side,
                body.close_pair,
                order_id,
                r.get("latency_ms"),
                latency_ms,
                r.get("status"),
                r.get("verified_flat"),
            )
            _close_op_finish(op_id, ok=True, result=r)
        else:
            log.warning(
                "CLOSE_INCOMPLETE op=%s symbol=%s side=%s status=%s verified_flat=%s error=%s remaining=%s",
                op_id,
                sym,
                body.position_side,
                r.get("status"),
                r.get("verified_flat"),
                r.get("error"),
                r.get("remaining"),
            )
            _close_op_finish(op_id, ok=False, result=r)
            raise HTTPException(status_code=409, detail=r)
    except HTTPException as he:
        detail = he.detail if isinstance(he.detail, dict) else {"ok": False, "error": str(he.detail)}
        detail = {**detail, "close_operation_id": op_id, "status": "CLOSE_FAILED"}
        _close_op_finish(op_id, ok=False, result=detail)
        log.warning(
            "CLOSE_FAILED op=%s symbol=%s side=%s error=%s",
            op_id,
            sym,
            body.position_side,
            detail.get("error"),
        )
        raise HTTPException(status_code=he.status_code, detail=detail) from he
    except Exception as e:
        detail = {"ok": False, "error": str(e)[:200], "close_operation_id": op_id, "status": "CLOSE_FAILED"}
        _close_op_finish(op_id, ok=False, result=detail)
        log.exception("CLOSE_FAILED op=%s symbol=%s", op_id, sym)
        raise HTTPException(status_code=400, detail=detail) from e
    finally:
        pair_gate.end_close(sym)

    pair_gate.record_order(
        symbol=sym,
        side="CLOSE_PAIR" if body.close_pair else f"CLOSE_{body.position_side or 'LEG'}",
        order_id=(r.get("closed") or [{}])[0].get("order") if r.get("closed") else r.get("order"),
        latency_ms=float(r.get("latency_ms") or 0),
        source="manual",
    )

    def _bg_after_manual_close() -> None:
        try:
            momentum_scanner.reconcile_from_exchange()
            connector.invalidate_positions_cache()
            _flush_scanner_snapshot()
        except Exception as e:
            log.warning("post-close reconcile: %s", e)

    threading.Thread(target=_bg_after_manual_close, daemon=True, name="close-reconcile").start()
    return r

@app.post("/api/close-all")
def api_close_all():
    """Close every open Binance position and reset scanner state."""
    if os.environ.get("FORWARD_DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on"):
        raise HTTPException(status_code=403, detail={"ok": False, "error": "FORWARD_DRY_RUN", "dry_run": True})
    if not connector.cfg.api_key and not connector.cfg.paper:
        raise HTTPException(status_code=401, detail={"ok": False, "error": "not connected"})
    try:
        open_syms = [
            str(p.get("symbol") or "").upper()
            for p in (connector.positions(force=True) or [])
            if float(p.get("volume") or 0) > 1e-12
        ]
    except Exception:
        open_syms = []
    pair_gate.begin_close_all(open_syms or ["*"])
    flat = False
    r: dict[str, Any] = {"ok": False, "closed": [], "broker": "binance"}
    try:
        r = connector.close_all_positions()
        flat = bool(r.get("ok")) and not r.get("remaining")
        if not flat:
            # One more settle + retry before giving up.
            time.sleep(1.0)
            r2 = connector.close_all_positions()
            if r2.get("closed"):
                r["closed"] = list(r.get("closed") or []) + list(r2.get("closed") or [])
            r["ok"] = bool(r2.get("ok")) and not r2.get("remaining")
            r["errors"] = r2.get("errors") or r.get("errors")
            r["remaining"] = r2.get("remaining")
            flat = bool(r.get("ok")) and not r.get("remaining")
        # Re-check live — if account is flat, never leave close_all_pending stuck.
        try:
            left = [
                p
                for p in (connector.positions(force=True) or [])
                if float(p.get("volume") or 0) > 1e-12
            ]
            if not left:
                flat = True
                r["ok"] = True
                r["remaining"] = []
        except Exception as e:
            log.warning("close-all flat recheck: %s", e)
        if not flat:
            # Keep gate pending so scanner cannot open while leftovers exist.
            # Stale release (TTL / flat heal) will clear it once exchange is empty.
            raise HTTPException(status_code=400, detail=r)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail={"ok": False, "error": str(e)}) from e
    finally:
        if flat:
            pair_gate.end_close_all(open_syms or ["*"])
        else:
            # Heal immediately if somehow already flat despite flat=False.
            pair_gate.release_stale_close_gates(lambda: connector.positions(force=True) or [])

    # Sync scanner reset BEFORE bg work — prevents instant re-entry on the flattened symbol.
    try:
        reset = momentum_scanner.reset_after_external_flatten(open_syms)
        r = {**r, "scanner_reset": reset}
    except Exception as e:
        log.warning("close-all scanner reset: %s", e)

    def _bg_after_close_all() -> None:
        try:
            momentum_scanner.reconcile_from_exchange()
            # Prefer next queued qualifier (not the just-closed dead pump).
            try:
                momentum_scanner._maybe_execute_best_pending()
            except Exception:
                pass
            connector.align_isolated_margin_open_symbols()
            connector.invalidate_positions_cache()
            _flush_scanner_snapshot()
        except Exception as e:
            log.warning("post-close-all reconcile: %s", e)

    threading.Thread(target=_bg_after_close_all, daemon=True, name="close-all-reconcile").start()
    if r.get("closed"):
        try:
            connector.remember_close_deals(list(r.get("closed") or []))
        except Exception as e:
            log.warning("close-all remember_close_deals: %s", e)
        r["deals_head"] = list(getattr(connector, "_last_good_deals", None) or [])[:30]
    return r


@app.post("/api/margin")
def api_margin(body: MarginBody):
    if os.environ.get("FORWARD_DRY_RUN", "").strip().lower() in ("1", "true", "yes", "on"):
        raise HTTPException(status_code=403, detail={"ok": False, "error": "FORWARD_DRY_RUN", "dry_run": True})
    r = connector.set_margin_type(body.margin_type, body.symbol)
    if not r.get("ok"):
        raise HTTPException(status_code=400, detail=r)
    actual = connector.symbol_margin_type(body.symbol)
    return {**r, "margin_type": actual, "aligned": actual == "ISOLATED"}


@app.get("/api/order/{order_id}")
def api_order_status(order_id: int, symbol: str = _DEFAULT_SYMBOL):
    """Poll order fill status for reconciliation."""
    if not connector.cfg.api_key:
        raise HTTPException(status_code=401, detail="not connected")
    try:
        row = connector._request(
            "GET",
            "/fapi/v1/order",
            {"symbol": symbol.upper(), "orderId": int(order_id)},
            signed=True,
        )
        return {"ok": True, "order": row}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@app.get("/api/income-summary")
def api_income_summary(since_ms: int):
    """Binance income since since_ms by type (realized, commission, funding, transfers) —
    the reconciler checks wallet change == this total."""
    if connector.cfg.paper or not connector.cfg.api_key:
        return {"ok": False, "error": "not_connected"}
    try:
        return connector.income_summary(int(since_ms))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:200]}


@app.get("/api/open-orders")
def api_open_orders(symbol: str):
    """Resting orders for one symbol (weight 1) — the reconciler checks every open leg has its TP."""
    sym = symbol.upper()
    if connector.cfg.paper or not connector.cfg.api_key:
        return {"ok": True, "symbol": sym, "orders": []}
    try:
        rows = connector.open_orders(sym) or []
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "symbol": sym, "orders": [], "error": str(e)[:200]}
    keep = ("orderId", "clientOrderId", "type", "side", "positionSide", "stopPrice", "price",
            "origQty", "closePosition", "reduceOnly", "status", "time")
    return {"ok": True, "symbol": sym, "orders": [{k: o.get(k) for k in keep} for o in rows]}


@app.get("/api/agents/status")
def api_agents_status():
    """Latest desk-agent reports + recent alerts (written by desk_agents/*, read-only here)."""
    import desk_agents.common as dac

    return dac.status_bundle()


@app.get("/api/trade-calendar")
def api_trade_calendar(days: int = 400):
    lim = max(30, min(730, int(days)))
    try:
        return connector.trade_pnl_calendar(lim)
    except Exception as e:
        log.warning("trade_calendar: %s", e)
        sticky = getattr(connector, "_last_good_calendar", None)
        if isinstance(sticky, dict) and sticky.get("days"):
            out = dict(sticky)
            out["stale"] = True
            out["ok"] = True
            out["error"] = str(e)
            return out
        return {"ok": False, "total_pnl": 0.0, "days": [], "error": str(e)}


_deals_refresh_lock = threading.Lock()
_deals_refresh_at = [0.0]


def _refresh_deals_in_background() -> None:
    """At most one userTrades refresh every 30 s; never blocks the caller."""
    now = time.time()
    if now - _deals_refresh_at[0] < 30.0 or not _deals_refresh_lock.acquire(blocking=False):
        return
    _deals_refresh_at[0] = now

    def _run() -> None:
        try:
            connector.recent_deals(200, None)
        except Exception as e:  # noqa: BLE001
            log.warning("background recent_deals: %s", e)
        finally:
            _deals_refresh_lock.release()

    threading.Thread(target=_run, name="deals-refresh", daemon=True).start()


@app.get("/api/logs")
def api_logs(limit: int = 50, symbol: str | None = None):
    lim = max(1, min(200, int(limit)))
    sym = symbol.upper() if symbol else None
    if connector.cfg.paper:
        from paper_simulator import paper_store

        return {"deals": paper_store.recent_deals(lim), "ok": True}
    sticky = list(getattr(connector, "_last_good_deals", None) or [])
    if sym:
        sticky = [d for d in sticky if str(d.get("symbol") or "").upper() == sym]
    sticky = sticky[:lim]
    if not connector.cfg.api_key:
        return {"deals": sticky, "ok": bool(sticky), "note": "not connected", "stale": bool(sticky)}
    # Fast path: fills land in the sticky list live (user stream + close results), so answer
    # instantly and refresh from Binance in the background (a fetch costs ~1.3 s on testnet).
    if getattr(connector, "_last_good_deals", None):
        _refresh_deals_in_background()
        return {
            "deals": sticky,
            "limit": lim,
            "symbol": sym,
            "ok": True,
            "stale": connector.rest_cooling_left() > 0.25,
            "cached": True,
        }
    try:
        cool = connector.rest_cooling_left()
        deals = connector.recent_deals(lim, sym)
        # Always prefer union: if fetch is shorter than sticky, sticky wins as base.
        if sticky and len(deals or []) < len(sticky):
            # recent_deals already unions into sticky store; re-read for response.
            fresh = list(getattr(connector, "_last_good_deals", None) or [])
            if sym:
                fresh = [d for d in fresh if str(d.get("symbol") or "").upper() == sym]
            deals = fresh[:lim] or deals or sticky
        if not deals and sticky:
            deals = sticky
        return {
            "deals": deals or sticky,
            "limit": lim,
            "symbol": sym,
            "ok": True,
            "stale": cool > 0.25,
        }
    except Exception as e:
        log.warning("recent_deals: %s", e)
        return {
            "deals": sticky,
            "error": str(e),
            "limit": lim,
            "ok": False,
            "stale": True,
        }


if __name__ == "__main__":
    import uvicorn

    settings = ensure_valid_or_exit()
    uvicorn.run(app, host=settings.host, port=settings.port)
