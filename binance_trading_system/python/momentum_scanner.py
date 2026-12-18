"""
Tick-by-tick multi-coin momentum scanner + retracement strategy (short-first).

Monitors 1m / 3m / 5m / 15m rolling % on every price tick (max study window 15m).
Entry: 15m move >= 5% gain, then >= 0.7% retrace from peak → Short (50% partition, 5x).
Recovery longs are OFF by default (RECOVERY_HEDGES_ENABLED; operator-ordered Nov 23 2026).
Opt-in `SCANNER_VARIANT=band_20_40`: same 15m short, only if 24h change is 20–40%, TP 10% / SL 8%.
Recovery (when on): +2% adverse from Short → Long 1 (40%, 10x); at +4% → Long 2 (40%, 10x).
Each recovery long requires a confirmed primary short, settle delay, and live adverse
(not peak-only latch). While the short is underwater, Long 1 / Long 2 stay paired
(no independent TP/0.5% trail) until rescue, invalidation, or a *net-clear* short TP
flattens all. Hard SHORT_TP while hedges are open is deferred when episode net is still
red (same discipline as SHORT_PULLBACK) — wait RESCUE / INVALIDATION / SMART_EXIT /
PARTITION_LOSS. Open legs are clipped so committed margin stays inside the $100
partition. A same-symbol floating loss of $100 flattens the pair.
Short TP at 2.5% down; the short trail keeps a profitable-MFE floor so it never acts
as a hard stop. Recovery longs are never left without the primary short.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import sys
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from execution_engine import ExecutionEngine, ExecutionSignal
from execution_guard import atomic_write_json
from leverage_policy import LONG1_LEVERAGE, LONG2_LEVERAGE, SHORT_LEVERAGE
from pair_isolation import pair_gate
from strategy_guards import (
    clamp_exit_cost_pct,
    clamp_pullback_mfe_pct,
    clamp_pullback_pct,
    clamp_smart_exit_pct,
    is_toxic_legacy_sizing,
    sanitize_partitions,
)

log = logging.getLogger("momentum_scanner")

GAIN_THRESHOLD_PCT = float(os.environ.get("SCANNER_GAIN_PCT", "5.0"))
RETRACE_ENTRY_PCT = float(os.environ.get("SCANNER_RETRACE_PCT", "0.7"))
# Live 15m must still be hot at entry — blocks stale latched pumps (e.g. 15m already -16%).
MIN_LIVE_ENTRY_PCT = float(os.environ.get("SCANNER_MIN_LIVE_ENTRY_PCT", "2.0"))
# Reject end-of-pump entries: live 15m must keep at least this fraction of latched peak gain.
MIN_LIVE_VS_LATCH_FRAC = float(os.environ.get("SCANNER_MIN_LIVE_VS_LATCH", "0.45"))
# After flatten, block same-symbol re-entry so a dead pump cannot instantly re-grab the slot.
# Floors are permanent — env may raise, never disable below Sep desk cadence.
ENTRY_COOLDOWN_MS = max(300_000, int(os.environ.get("SCANNER_ENTRY_COOLDOWN_MS", "300000")))
# After a failed hedge episode, keep the name out longer — protects the Sep grind cadence.
INVALIDATION_COOLDOWN_MS = max(1_200_000, int(os.environ.get("SCANNER_INVALIDATION_COOLDOWN_MS", "1200000")))  # 20m
EPISODE_COOLDOWN_MS = max(600_000, int(os.environ.get("SCANNER_EPISODE_COOLDOWN_MS", "600000")))  # 10m
# Desk quality: only fade names with enough 24h quote volume (USDT). Not a strategy knob.
MIN_QUOTE_VOL_24H = max(10_000_000.0, float(os.environ.get("SCANNER_MIN_QUOTE_VOL_24H", "10000000")))
# Live default band_20_40 (operator-ordered Nov 25 2026): 1s WF BT +$195 / FW +$321, TP10/SL8, vol≥$15M.
# SCANNER_VARIANT=sep_retrace07 restores the old unbounded 5%/0.7% short, TP 2.5 / SL 6.5.
SCANNER_VARIANT = os.environ.get("SCANNER_VARIANT", "band_20_40").strip().lower()
MIN_PCT_24H = float(os.environ.get("SCANNER_MIN_24H_PCT", "-1e9"))
MAX_PCT_24H = float(os.environ.get("SCANNER_MAX_24H_PCT", "1e9"))
# Reconcile less often — 5s force REST was a live 429 source.
RECONCILE_INTERVAL_MS = max(12_000, int(os.environ.get("SCANNER_RECONCILE_MS", "12000")))
# Flat/idle: force positionRisk every 12s burned ~230 weight × 5/min → soft limit → 418.
# Sep premium: 120s idle share keeps IP under soft limit while flat.
RECONCILE_IDLE_MS = max(60_000, int(os.environ.get("SCANNER_RECONCILE_IDLE_MS", "120000")))
# Do not short after the move is largely over (chasing a dump from peak).
MAX_RETRACE_ENTRY_PCT = float(os.environ.get("SCANNER_MAX_RETRACE_ENTRY_PCT", "12.0"))
SHORT_TP_PCT = float(os.environ.get("SCANNER_SHORT_TP_PCT", "2.5"))
# One "skipped" line per coin per 15 min. At 30 s they were 99% of the log and rotated trades out of it.
# 24h stats refresh every ~3 min; past this age they may not be used to open a trade.
MARKET_STATS_MAX_AGE_S = 900.0
SKIP_LOG_EVERY_MS = 900_000
TP_RESTORE_RETRY_S = float(os.environ.get("SCANNER_TP_RESTORE_RETRY_S", "300"))
# Resting exchange stop at the INVALIDATION level (execution only — same 8% rule). The bot's own
# 1-second check stays; the exchange order covers tick gaps and bot/server downtime.
EXCHANGE_STOP_ENABLED = os.environ.get("SCANNER_EXCHANGE_STOP", "1").strip().lower() in ("1", "true", "yes", "on")
# Recovery longs off by default. SCANNER_RECOVERY_HEDGES=1 restores Long 1 / Long 2.
RECOVERY_HEDGES_ENABLED = os.environ.get("SCANNER_RECOVERY_HEDGES", "0").strip().lower() in ("1", "true", "yes", "on")
# Adverse move for recovery longs — price rising ABOVE the primary short entry.
LONG1_ADVERSE_PCT = float(os.environ.get("SCANNER_LONG1_PCT", "2.0"))
LONG2_ADVERSE_PCT = float(os.environ.get("SCANNER_LONG2_PCT", "4.0"))
LONG_TP_PCT = float(os.environ.get("SCANNER_LONG_TP_PCT", "2.5"))
# Recovery longs may trail only when the primary short is already in profit.
# While the short is underwater, hedges stay on (paired hold) until rescue / invalidation /
# short TP — independent 0.5% pullback was the L→wipe loophole.
LONG_HEDGE_PULLBACK_PCT = max(0.05, float(os.environ.get("SCANNER_LONG_PULLBACK_PCT", "0.5")))
LONG_BOTH_PULLBACK_PCT = LONG_HEDGE_PULLBACK_PCT
# Paired rescue: close all when hedge profit covers short loss + this % of partition.
HEDGE_RESCUE_BUFFER_PCT = max(0.0, float(os.environ.get("SCANNER_RESCUE_BUFFER_PCT", "1.0")))
# Hedged pair is net long ($800 vs $250): a fade after L1/L2 has no other exit.
# Default 0 = Sep desk (no 24h PAIR_TIME). Set env >0 only for explicit trials.
HEDGED_MAX_HOLD_MS = int(os.environ.get("SCANNER_HEDGED_MAX_HOLD_MS", "0"))
# Hard pair invalidation from short entry (circuit breaker after failed fade).
PAIR_INVALIDATION_PCT = max(3.0, float(os.environ.get("SCANNER_INVALIDATION_PCT", "6.5")))
if SCANNER_VARIANT == "band_20_40":
    if "SCANNER_MIN_24H_PCT" not in os.environ:
        MIN_PCT_24H = 20.0
    if "SCANNER_MAX_24H_PCT" not in os.environ:
        MAX_PCT_24H = 40.0
    if "SCANNER_SHORT_TP_PCT" not in os.environ:
        SHORT_TP_PCT = 10.0
    if "SCANNER_INVALIDATION_PCT" not in os.environ:
        PAIR_INVALIDATION_PCT = 8.0
    if "SCANNER_MIN_QUOTE_VOL_24H" not in os.environ:
        MIN_QUOTE_VOL_24H = max(MIN_QUOTE_VOL_24H, 15_000_000.0)
# cand_a = band_20_40 plus three entry filters (1s tick replay Jul 28 – Dec 3 2026: +$762.85 / 396 trades,
# PF 1.19, 15/19 green weeks, vs band_20_40 +$748.87 / PF 1.13 / 9/19). Testnet trial only.
#   - wait for a 3% pullback from the pump peak (not 0.7%)
#   - 24h quote volume >= $30M (not $15M)
#   - after an INVALIDATION stop, block that coin for 24 h (not 20 min)
#   - 24h band floor 22% (not 20%): Jul 28 - Dec 13 +$1,349 / PF 1.31 / t 2.80 in the 1s replay
if SCANNER_VARIANT == "cand_a":
    # Floor 22%: entries at +20-22% 24h lost money in both Jul-Sep and Oct-Dec (trend start, not exhaustion).
    if "SCANNER_MIN_24H_PCT" not in os.environ:
        MIN_PCT_24H = 22.0
    if "SCANNER_MAX_24H_PCT" not in os.environ:
        MAX_PCT_24H = 40.0
    if "SCANNER_SHORT_TP_PCT" not in os.environ:
        SHORT_TP_PCT = 10.0
    if "SCANNER_INVALIDATION_PCT" not in os.environ:
        PAIR_INVALIDATION_PCT = 8.0
    if "SCANNER_RETRACE_PCT" not in os.environ:
        RETRACE_ENTRY_PCT = 3.0
    if "SCANNER_MIN_QUOTE_VOL_24H" not in os.environ:
        MIN_QUOTE_VOL_24H = max(MIN_QUOTE_VOL_24H, 30_000_000.0)
    if "SCANNER_INVALIDATION_COOLDOWN_MS" not in os.environ:
        INVALIDATION_COOLDOWN_MS = max(INVALIDATION_COOLDOWN_MS, 86_400_000)
# Primary short trail — bounce off the trough, only after a profitable MFE.
SHORT_TRAIL_PULLBACK_PCT = clamp_pullback_pct(float(os.environ.get("SCANNER_SHORT_PULLBACK_PCT", "1.5")))
SHORT_TRAIL_MIN_MFE_PCT = clamp_pullback_mfe_pct(
    float(os.environ.get("SCANNER_SHORT_PULLBACK_MFE_PCT", "1.5"))
)
# Settle delay after the primary short fills before any recovery long may arm.
# Floor 3s — env may lengthen, never zero (early L1/L2 race).
LONG_ENTRY_DELAY_MS = max(3_000, int(os.environ.get("SCANNER_LONG_DELAY_MS", "3000")))
# Adopt/external short notional may not exceed this × locked short target ($250).
MAX_ADOPT_SHORT_NOTIONAL_MULT = 1.25
# Smart exit floor — env 1.0 is forced up to 6.0; 0 disables.
SMART_EXIT_NET_PCT = clamp_smart_exit_pct(float(os.environ.get("SCANNER_SMART_EXIT_PCT", "6.0")))
EXIT_COST_BUFFER_PCT = clamp_exit_cost_pct(float(os.environ.get("SCANNER_EXIT_COST_PCT", "0.8")))
# Leverage fixed in leverage_policy.py — primary Short 5x, Long 1 / Long 2 10x sizing.
# Sep 23–25 lock: partition USD is frozen at $100. Env / UI / login mode must never drift it.
LOCKED_PARTITION_USD = 100.0
PARTITION_USD_LOCKED = True
DEFAULT_PARTITION_USD = LOCKED_PARTITION_USD
SHORT_PARTITION_PCT = float(os.environ.get("SCANNER_SHORT_PARTITION_PCT", "50"))
LONG1_PARTITION_PCT = float(os.environ.get("SCANNER_LONG1_PARTITION_PCT", "40"))
LONG2_PARTITION_PCT = float(os.environ.get("SCANNER_LONG2_PARTITION_PCT", "40"))
SHORT_PARTITION_PCT, LONG1_PARTITION_PCT, LONG2_PARTITION_PCT, _ = sanitize_partitions(
    SHORT_PARTITION_PCT, LONG1_PARTITION_PCT, LONG2_PARTITION_PCT
)
MAX_WATCHLIST = int(os.environ.get("SCANNER_MAX_WATCH", "80"))
ONE_TRADE_AT_A_TIME = os.environ.get("SCANNER_ONE_TRADE", "1").strip().lower() not in ("0", "false", "off")
SUBMIT_STALE_MS = int(os.environ.get("SCANNER_SUBMIT_STALE_MS", "90000"))
# Exponential backoff after a failed close so a stuck exit cannot re-fire every tick.
CLOSE_BACKOFF_BASE_MS = int(os.environ.get("SCANNER_CLOSE_BACKOFF_MS", "500"))
CLOSE_BACKOFF_MAX_MS = int(os.environ.get("SCANNER_CLOSE_BACKOFF_MAX_MS", "30000"))
# Min gap between per-tick adoption probes for one symbol (each probe hits signed REST).
ADOPT_RETRY_MS = int(os.environ.get("SCANNER_ADOPT_RETRY_MS", "5000"))
PENDING_STALE_MS = int(os.environ.get("SCANNER_PENDING_STALE_MS", "120000"))
PENDING_QUEUE_MS = int(os.environ.get("SCANNER_PENDING_QUEUE_MS", "1800000"))
SIGNALS_PER_TF = int(os.environ.get("SCANNER_SIGNALS_PER_TF", "5"))
TIMEFRAMES_MIN = (1, 3, 5, 15)
ENTRY_TIMEFRAME = os.environ.get("SCANNER_ENTRY_TF", "15m").strip().lower()
SIGNAL_WINDOW_SEC = {f"{m}m": m * 60 for m in TIMEFRAMES_MIN}
def _default_risk_path() -> str:
    explicit = os.environ.get("SCANNER_RISK_CONFIG_PATH")
    if explicit:
        return explicit
    base = os.path.basename(sys.argv[0] if sys.argv else "")
    # Test processes must not read or write the operator halt file.
    if base.startswith("test_"):
        return os.path.join(tempfile.gettempdir(), f"bilshenz-test-risk-{os.getpid()}.json")
    return "/var/lib/bilshenz/scanner-risk.json"


RISK_CONFIG_PATH = _default_risk_path()

# Risk guardian (desk_agents/risk_guardian.py) writes this file. While halted, no NEW entries;
# exits always run. Only the operator clears it (risk-guardian resume) — the app cannot.
RISK_GUARD_PATH = os.environ.get("RISK_GUARD_FILE") or os.path.join(
    os.path.dirname(RISK_CONFIG_PATH) or ".", "risk-guard.json"
)
_risk_guard_cache: list[Any] = [0.0, {}]


def risk_guard_state() -> dict[str, Any]:
    """Guardian halt + symbol blocks. Read at most every 2 s; a bad file never blocks trading."""
    now = time.time()
    if now - float(_risk_guard_cache[0]) < 2.0:
        return dict(_risk_guard_cache[1])
    state: dict[str, Any] = {}
    try:
        with open(RISK_GUARD_PATH, encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict):
            state = raw
    except FileNotFoundError:
        state = {}
    except Exception as e:  # noqa: BLE001
        log.warning("risk guard file unreadable (%s) — ignoring", e)
        state = {}
    _risk_guard_cache[0] = now
    _risk_guard_cache[1] = state
    return dict(state)

MAGIC_SHORT = 88001
MAGIC_LONG1 = 88002
MAGIC_LONG2 = 88003

STATUS_SCANNING = "Scanning"
STATUS_WATCHING = "Watching"
STATUS_PENDING = "Pending"
STATUS_SHORT = "Short"
STATUS_LONG1 = "Long 1"
STATUS_LONG2 = "Long 2"
STATUS_CLOSED = "Closed"


def _env_truthy(name: str, default: str = "") -> bool:
    v = os.environ.get(name, default).strip().lower()
    return v in ("1", "true", "yes", "on")


def _exec_env_blocked() -> tuple[bool, str]:
    """Server env kill-switches — SCANNER_EXEC=0 or FORWARD_DRY_RUN=1."""
    if os.environ.get("SCANNER_EXEC", "1").strip().lower() in ("0", "false", "off"):
        return True, "SCANNER_EXEC=0"
    if _env_truthy("FORWARD_DRY_RUN"):
        return True, "FORWARD_DRY_RUN"
    return False, ""


@dataclass
class PricePoint:
    ts_ms: int
    price: float


@dataclass
class LegPosition:
    side: str
    entry: float
    qty: float
    leverage: int
    magic: int
    tp_price: float | None = None


@dataclass
class CoinStrategy:
    symbol: str
    price: float = 0.0
    pct_1m: float = 0.0
    pct_3m: float = 0.0
    pct_5m: float = 0.0
    pct_15m: float = 0.0
    pct_24h: float = 0.0
    quote_vol_24h: float = 0.0
    funding_rate: float | None = None
    best_pct: float = 0.0
    best_tf: str = ""
    qualifying_pct: float = 0.0
    status: str = STATUS_SCANNING
    highest_price: float | None = None
    retrace_pct: float = 0.0
    short: LegPosition | None = None
    long1: LegPosition | None = None
    long2: LegPosition | None = None
    long1_was_closed: bool = False
    long2_was_closed: bool = False
    short_was_closed: bool = False
    long1_peak_price: float | None = None
    long2_peak_price: float | None = None
    # Lowest price seen since the primary short filled — anchor for the short trail.
    short_trough_price: float | None = None
    long1_opened_ms: int = 0
    long2_opened_ms: int = 0
    short_opened_ms: int = 0
    short_adverse_peak_pct: float = 0.0
    independent_legs_mode: bool = False
    unrealized_pnl: float = 0.0
    last_update_ms: int = 0
    entry_signal_key: str = ""
    submitted_entry_signal_id: str = ""
    submitted_long1_signal_id: str = ""
    submitted_long2_signal_id: str = ""
    entry_submit_ms: int = 0
    long1_submit_ms: int = 0
    long2_submit_ms: int = 0
    # Last exit reason per recovery leg — SIBLING_WIPE means accidental shared-LONG wipe.
    last_long1_exit_reason: str = ""
    last_long2_exit_reason: str = ""
    _history: deque[PricePoint] = field(default_factory=lambda: deque(maxlen=2500))

    def active(self) -> bool:
        return self.status in (STATUS_WATCHING, STATUS_PENDING, STATUS_SHORT, STATUS_LONG1, STATUS_LONG2)


def _defer_when_book_unknown(fn: Callable[..., None]) -> Callable[..., None]:
    """An unreadable book blocks this attempt. It must not raise out of the tick."""

    @functools.wraps(fn)
    def wrapper(self: "MomentumScanner", coin: "CoinStrategy") -> None:
        from binance_connector import PositionsUnavailable

        try:
            fn(self, coin)
        except PositionsUnavailable as e:
            self._last_exec_error = f"{coin.symbol}: positions_unavailable"
            log.warning("scanner %s %s deferred, book unconfirmed: %s", coin.symbol, fn.__name__, e)

    return wrapper


class MomentumScanner:
    """Runs on every mini-ticker tick across USDT-M perpetual symbols."""

    def __init__(
        self,
        connector: Any,
        get_testnet: Callable[[], bool],
        on_snapshot: Callable[[list[dict[str, Any]]], None] | None = None,
    ) -> None:
        self._connector = connector
        self._get_testnet = get_testnet
        self._on_snapshot = on_snapshot
        self._symbols_usdt: set[str] = set()
        self._coins: dict[str, CoinStrategy] = {}
        self._in_flight: set[str] = set()
        self._entry_cooldown_until_ms: dict[str, int] = {}
        self._lock = threading.RLock()
        self._last_broadcast = 0.0
        self._last_queue_block_log_ms = 0
        self._enabled = os.environ.get("SCANNER_ENABLED", "1").strip().lower() not in ("0", "false", "off")
        self._one_at_a_time = ONE_TRADE_AT_A_TIME
        self._trades_closed_today = 0
        self._trades_day_key = self._utc_day_key()
        self._partition_usd = DEFAULT_PARTITION_USD
        self._short_pct = SHORT_PARTITION_PCT
        self._long1_pct = LONG1_PARTITION_PCT
        self._long2_pct = LONG2_PARTITION_PCT
        self._risk_locked = True
        self._user_exec_halted = False
        self._load_persisted_risk()
        self._force_locked_partition_usd(persist=True)
        self._risk_locked = True
        self._recent_signals: deque[dict[str, Any]] = deque(maxlen=48)
        self._last_exec_error: str | None = None
        self._session_ok_cache: tuple[float, tuple[bool, str]] | None = None
        self._tf_emit_times: dict[str, deque[float]] = {
            f"{m}m": deque(maxlen=SIGNALS_PER_TF + 2) for m in TIMEFRAMES_MIN
        }
        self._engine = ExecutionEngine(
            connector,
            session_ok=self._order_session_ok,
            max_open_trades=lambda: 1 if self._one_at_a_time else 999,
            # Count open symbols only — recovery legs on the same symbol are exempt in the engine.
            open_trade_count=lambda: 1 if self._global_active_symbol() else 0,
        )
        self._engine.set_isolation_hooks(
            can_open=lambda sym: pair_gate.can_open(
                sym, self._global_active_symbol, self._exchange_positions_for_gate
            ),
            close_pending=pair_gate.is_close_pending,
        )
        self._last_exec_latency_ms: float | None = None
        self._last_reconcile_ms: int = 0
        self._volume_map_ready: bool = False
        self._liquidity_skip_log_ms: dict[str, int] = {}
        self._band_skip_log_ms: dict[str, int] = {}
        # Close-failure backoff per symbol — a stuck close (e.g. -4131/-4016 walk) must not
        # be retried on every tick for minutes. `_close_fail_ms` = next allowed attempt.
        self._close_fail_ms: dict[str, int] = {}
        self._close_fail_count: dict[str, int] = {}
        self._short_syms_cache: tuple[float, set[str]] | None = None
        self._adopt_attempt_ms: dict[str, int] = {}
        self._last_known_active_symbol: str | None = None
        # Paper-only side-by-side test of rule variants (no orders). Never allowed to break trading.
        self._shadow = None
        if os.environ.get("SHADOW_VARIANTS", "1").strip().lower() not in ("0", "false", "no", "off"):
            try:
                from shadow_variant import ShadowBooks

                self._shadow = ShadowBooks()
            except Exception as e:  # noqa: BLE001
                log.warning("shadow books disabled: %s", e)
        self._exit_outcomes: deque[dict[str, Any]] = deque(maxlen=128)
        self._recovery_required = False
        self._recovery_complete = True
        # Legs whose order outcome is unknown. Only these may resend after the TTL. A clear
        # refusal is not resent, as before: changing that is a strategy decision.
        self._resend_after_ttl: set[tuple[str, str]] = set()
        self._last_qty_gap: dict[tuple[str, str], tuple[str, str, float]] = {}
        self._last_tick_mono = 0.0
        self._load_entry_cooldowns()

    @property
    def engine(self) -> ExecutionEngine:
        return self._engine

    def require_startup_recovery(self) -> None:
        """No new primary entry until one reconcile has confirmed the book."""
        self._recovery_required = True
        self._recovery_complete = False

    def _new_exposure_block(self) -> str:
        if self._recovery_required and not self._recovery_complete:
            return "startup_recovery_incomplete"
        if self._engine.breaker.blocked():
            return "circuit_open"
        if self._engine.unknown_symbols():
            return "order_outcome_unknown"
        return ""

    def _fresh_leg_volumes(self, symbol: str) -> tuple[float, float] | None:
        """(short, long) from a live read, past the sticky book. None when it cannot be read."""
        try:
            rows = self._connector.positions(symbol, force=True, bypass_rest_cool=True) or []
        except Exception as e:  # noqa: BLE001
            log.warning("fresh book %s unavailable: %s", symbol, e)
            return None
        short = sum(float(p.get("volume") or 0) for p in rows if p.get("positionSide") == "SHORT")
        long_ = sum(float(p.get("volume") or 0) for p in rows if p.get("positionSide") == "LONG")
        return short, long_

    def _cooldown_path(self) -> str:
        return os.path.join(os.path.dirname(RISK_CONFIG_PATH) or ".", "scanner-cooldowns.json")

    def _load_entry_cooldowns(self) -> None:
        """A restart must not shorten a cooldown. A bad file loses cooldowns, nothing more."""
        try:
            with open(self._cooldown_path(), encoding="utf-8") as fh:
                raw = json.load(fh)
            now = int(time.time() * 1000)
            self._entry_cooldown_until_ms = {
                str(k).upper(): int(v) for k, v in raw.items() if int(v) > now
            }
        except FileNotFoundError:
            return
        except Exception as e:  # noqa: BLE001
            log.warning("entry cooldown file ignored: %s", e)

    def _persist_entry_cooldowns(self) -> None:
        now = int(time.time() * 1000)
        live = {k: v for k, v in self._entry_cooldown_until_ms.items() if v > now}
        try:
            atomic_write_json(self._cooldown_path(), live)
        except Exception as e:  # noqa: BLE001
            log.warning("entry cooldown persist: %s", e)

    def _exchange_positions(self) -> list[dict[str, Any]]:
        """Live/cached book. Must NEVER swallow PositionsUnavailable as [] (false SHORT_GONE)."""
        from binance_connector import PositionsUnavailable

        fn = getattr(self._connector, "confirmed_positions", None) or getattr(
            self._connector, "positions", None
        )
        if not callable(fn):
            return []
        try:
            return fn() or []
        except PositionsUnavailable:
            raise
        except Exception as e:
            # Network/cool errors that look like unavailable — fail closed, not empty.
            msg = str(e).lower()
            if "cooling" in msg or "429" in msg or "unconfirmed" in msg or "unavailable" in msg:
                raise PositionsUnavailable(str(e)) from e
            log.warning("exchange_positions: %s", e)
            raise PositionsUnavailable(str(e)) from e

    def _exchange_positions_for_gate(self) -> list[dict[str, Any]]:
        """Pair-gate view: on unavailable book, expose scanner-known opens (fail closed)."""
        from binance_connector import PositionsUnavailable

        try:
            return self._exchange_positions()
        except PositionsUnavailable:
            out: list[dict[str, Any]] = []
            for coin in self._coins.values():
                if coin.short:
                    out.append(
                        {
                            "symbol": coin.symbol,
                            "volume": float(coin.short.qty or 0),
                            "positionSide": "SHORT",
                            "type": "SELL",
                        }
                    )
                long_qty = 0.0
                if coin.long1:
                    long_qty += float(coin.long1.qty or 0)
                if coin.long2:
                    long_qty += float(coin.long2.qty or 0)
                if long_qty > 1e-12:
                    out.append(
                        {
                            "symbol": coin.symbol,
                            "volume": long_qty,
                            "positionSide": "LONG",
                            "type": "BUY",
                        }
                    )
            return out

    def _is_flat_for_reconcile(self) -> bool:
        """True when scanner and sticky book show no open legs — slow idle REST."""
        if self._engine.unknown_symbols():
            return False
        for coin in self._coins.values():
            if getattr(coin, "short", None) or getattr(coin, "long1", None) or getattr(coin, "long2", None):
                return False
        try:
            rows = getattr(self._connector, "cached_positions", lambda: [])() or []
            for p in rows:
                if float(p.get("volume") or 0) > 1e-12:
                    return False
        except Exception:
            pass
        return True

    def _cached_short_symbols(self) -> set[str]:
        """Symbols with a live short from the cached positions snapshot.

        Deliberately avoids `exchange_short_qty`, which forces a signed REST call —
        this runs on every tick, so it must never touch the network per symbol.
        """
        from binance_connector import PositionsUnavailable

        now = time.time()
        cached = self._short_syms_cache
        if cached and now - cached[0] < 1.0:
            return cached[1]
        syms: set[str] = set()
        try:
            rows = self._exchange_positions()
        except PositionsUnavailable:
            # Keep prior snapshot through cool — empty set would false-clear shorts.
            if cached:
                return cached[1]
            return set()
        for p in rows:
            sym = str(p.get("symbol") or "").upper()
            if not sym:
                continue
            pos_side = str(p.get("positionSide") or "").upper()
            side = str(p.get("type") or p.get("side") or "").upper()
            if pos_side == "LONG":
                continue
            if (side == "SELL" or pos_side == "SHORT") and float(p.get("volume") or 0) > 1e-12:
                syms.add(sym)
        self._short_syms_cache = (now, syms)
        return syms

    def _exchange_short_leg(self, symbol: str) -> dict[str, Any] | None:
        """Live Binance short leg for symbol — the primary leg of every pair."""
        fn = getattr(self._connector, "exchange_short_qty", None)
        if callable(fn) and fn(symbol.upper()) > 1e-12:
            sym = symbol.upper()
            for p in self._exchange_positions():
                if str(p.get("symbol") or "").upper() != sym:
                    continue
                side = str(p.get("type") or p.get("side") or "").upper()
                pos_side = str(p.get("positionSide") or "").upper()
                if pos_side == "LONG":
                    continue
                if side == "SELL" or pos_side == "SHORT":
                    vol = float(p.get("volume") or 0)
                    if vol > 1e-12:
                        return p
        sym = symbol.upper()
        for p in self._exchange_positions():
            if str(p.get("symbol") or "").upper() != sym:
                continue
            side = str(p.get("type") or p.get("side") or "").upper()
            pos_side = str(p.get("positionSide") or "").upper()
            if pos_side == "LONG":
                continue
            if side == "SELL" or pos_side == "SHORT":
                vol = float(p.get("volume") or 0)
                if vol > 1e-12:
                    return p
        return None

    def _force_confirm_short_open(self, symbol: str) -> tuple[bool, bool]:
        """Bypass cool/weight and force a signed book read for SHORT_GONE decisions.

        Returns (still_has_short, confirmed). confirmed=False means book unreadable — defer.
        """
        from binance_connector import PositionsUnavailable

        sym = symbol.upper()
        if getattr(self._connector.cfg, "paper", False):
            coin = self._coins.get(sym)
            return bool(coin and coin.short), True
        try:
            rows = self._connector.positions(sym, force=True, bypass_rest_cool=True) or []
        except PositionsUnavailable:
            return False, False
        except Exception as e:
            msg = str(e).lower()
            if "cooling" in msg or "unconfirmed" in msg or "unavailable" in msg or "418" in msg or "429" in msg:
                return False, False
            log.warning("force confirm short %s: %s", sym, e)
            return False, False
        still = False
        for p in rows:
            pos_side = str(p.get("positionSide") or "").upper()
            side = str(p.get("type") or p.get("side") or "").upper()
            if pos_side == "LONG":
                continue
            if (side == "SELL" or pos_side == "SHORT") and float(p.get("volume") or 0) > 1e-12:
                still = True
                break
        # Refresh sticky so the next tick does not re-enter false SHORT_GONE on empty cache.
        try:
            apply = getattr(self._connector, "apply_symbol_positions_snapshot", None)
            if callable(apply):
                apply(sym, list(rows))
        except Exception:
            pass
        return still, True

    def _snapshot_symbol_legs_to_sticky(self, coin: CoinStrategy) -> None:
        """After fills: write scanner legs into sticky book — prevents weight-cool empty → SHORT_GONE."""
        apply = getattr(self._connector, "apply_symbol_positions_snapshot", None)
        if not callable(apply):
            return
        sym = coin.symbol.upper()
        legs: list[dict[str, Any]] = []
        if coin.short:
            legs.append(
                {
                    "symbol": sym,
                    "volume": float(coin.short.qty or 0),
                    "positionSide": "SHORT",
                    "type": "SELL",
                    "leg": "SHORT",
                    "price_open": float(coin.short.entry or 0),
                    "leverage": int(coin.short.leverage or SHORT_LEVERAGE),
                    "exchange_leverage": int(coin.short.leverage or SHORT_LEVERAGE),
                    "profit": 0.0,
                    "magic": int(coin.short.magic or MAGIC_SHORT),
                }
            )
        for leg, label in ((coin.long1, "LONG1"), (coin.long2, "LONG2")):
            if not leg:
                continue
            legs.append(
                {
                    "symbol": sym,
                    "volume": float(leg.qty or 0),
                    "positionSide": "LONG",
                    "type": "BUY",
                    "leg": label,
                    "price_open": float(leg.entry or 0),
                    "leverage": int(leg.leverage or LONG1_LEVERAGE),
                    "exchange_leverage": int(leg.leverage or LONG1_LEVERAGE),
                    "profit": 0.0,
                    "magic": int(leg.magic or 0),
                }
            )
        try:
            apply(sym, legs)
        except Exception as e:
            log.debug("sticky snapshot %s: %s", sym, e)

    def _exchange_has_short(self, symbol: str) -> bool:
        if getattr(self._connector.cfg, "paper", False):
            coin = self._coins.get(symbol.upper())
            return bool(coin and coin.short)
        from binance_connector import PositionsUnavailable

        try:
            fn = getattr(self._connector, "exchange_short_qty", None)
            if callable(fn):
                return float(fn(symbol) or 0) > 1e-12
            return self._exchange_short_leg(symbol) is not None
        except PositionsUnavailable:
            # Cool/418: book unconfirmed — do not demote sticky Pending (and never blow /health).
            return True

    def _exchange_long_leg(self, symbol: str) -> dict[str, Any] | None:
        """Live Binance long leg for symbol — shared by recovery Long 1 / Long 2."""
        fn = getattr(self._connector, "exchange_long_qty", None)
        if callable(fn) and fn(symbol.upper()) > 1e-12:
            sym = symbol.upper()
            for p in self._exchange_positions():
                if str(p.get("symbol") or "").upper() != sym:
                    continue
                side = str(p.get("type") or p.get("side") or "").upper()
                pos_side = str(p.get("positionSide") or "").upper()
                if pos_side == "SHORT":
                    continue
                if side == "BUY" or pos_side == "LONG":
                    vol = float(p.get("volume") or 0)
                    if vol > 1e-12:
                        return p
        sym = symbol.upper()
        for p in self._exchange_positions():
            if str(p.get("symbol") or "").upper() != sym:
                continue
            side = str(p.get("type") or p.get("side") or "").upper()
            pos_side = str(p.get("positionSide") or "").upper()
            if pos_side == "SHORT":
                continue
            if side == "BUY" or pos_side == "LONG":
                vol = float(p.get("volume") or 0)
                if vol > 1e-12:
                    return p
        return None

    def _exchange_has_long(self, symbol: str) -> bool:
        if getattr(self._connector.cfg, "paper", False):
            coin = self._coins.get(symbol.upper())
            return bool(coin and (coin.long1 or coin.long2))
        fn = getattr(self._connector, "exchange_long_qty", None)
        if callable(fn):
            return float(fn(symbol) or 0) > 1e-12
        return self._exchange_long_leg(symbol) is not None

    def _exchange_has_orphan_long(self, symbol: str) -> bool:
        """Standalone long on exchange with no short — illegal under short-first policy."""
        if getattr(self._connector.cfg, "paper", False):
            return False
        long_fn = getattr(self._connector, "exchange_long_qty", None)
        short_fn = getattr(self._connector, "exchange_short_qty", None)
        if not callable(long_fn) or not callable(short_fn):
            return False
        return float(long_fn(symbol) or 0) > 1e-12 and float(short_fn(symbol) or 0) <= 1e-12

    def _sync_short_entry_from_exchange(self, coin: CoinStrategy) -> float:
        """Use exchange entry price for adverse % — avoids false triggers from bad fills."""
        short = coin.short
        if not short:
            return 0.0
        entry = float(short.entry or 0)
        if getattr(self._connector.cfg, "paper", False):
            return entry
        from binance_connector import PositionsUnavailable

        try:
            ex_leg = self._exchange_short_leg(coin.symbol)
        except PositionsUnavailable:
            # 418/429 cool: keep the entry we hold. Raising here aborted _manage_positions
            # before INVALIDATION / RESCUE / SHORT_TP on every tick of the cool.
            return entry
        if ex_leg:
            ex_entry = float(ex_leg.get("price_open") or 0)
            if ex_entry > 0:
                if abs(ex_entry - float(short.entry or 0)) > 1e-12 and short.tp_price:
                    # TP was set from the booked fill; keep it SHORT_TP_PCT below the real entry.
                    short.tp_price = ex_entry * (1.0 - SHORT_TP_PCT / 100.0)
                entry = ex_entry
                short.entry = ex_entry
        return entry

    def _short_adverse_pct(self, coin: CoinStrategy) -> float:
        """Adverse move vs the primary short — price rising above the short entry."""
        if not coin.short:
            return 0.0
        entry = self._sync_short_entry_from_exchange(coin)
        if entry <= 0 or coin.price <= 0:
            return 0.0
        return ((coin.price - entry) / entry) * 100.0

    def _exchange_long_covers_recovery(self, coin: CoinStrategy, *, legs: int = 1) -> bool:
        """True when exchange LONG already approximates legs of recovery sizing."""
        if getattr(self._connector.cfg, "paper", False):
            return False
        price = float(coin.price or 0) or float((coin.short.entry if coin.short else 0) or 0)
        if price <= 0:
            return False
        fn = getattr(self._connector, "exchange_long_qty", None)
        if not callable(fn):
            return False
        ex_long = float(fn(coin.symbol) or 0)
        if ex_long <= 1e-12:
            return False
        one = self._qty_for(coin.symbol, price, LONG1_LEVERAGE, self._long1_pct)
        if one <= 0:
            return False
        need = one * max(1, int(legs))
        return ex_long >= need * 0.85

    def _long1_entry_allowed(self, coin: CoinStrategy) -> bool:
        """Long 1 after primary short + settle delay when price is live ≥2% above short entry."""
        if not RECOVERY_HEDGES_ENABLED:
            return False
        if not coin.short or coin.short_was_closed:
            return False
        if coin.long1 is not None or coin.long1_was_closed:
            return False
        if not self._exchange_has_short(coin.symbol):
            log.warning("scanner LONG1 blocked %s: no exchange short", coin.symbol)
            return False
        # Never stack a fresh Long1 on top of an already-sized recovery LONG.
        if self._exchange_long_covers_recovery(coin, legs=1):
            log.info("scanner LONG1 skipped %s: exchange LONG already covers recovery", coin.symbol)
            self._adopt_symbol_from_exchange(coin)
            return False
        if not self._short_settle_elapsed(coin):
            return False
        live_adv = self._short_adverse_pct(coin)
        if live_adv > coin.short_adverse_peak_pct:
            coin.short_adverse_peak_pct = live_adv
        # Never arm a hedge into/through the invalidation band (gap → instant wipe).
        if live_adv >= PAIR_INVALIDATION_PCT:
            return False
        # Require live adverse — peak-only latched longs into fades and got scraped.
        if live_adv < LONG1_ADVERSE_PCT:
            return False
        return True

    def _long2_entry_allowed(self, coin: CoinStrategy) -> bool:
        """Long 2 at live ≥4% above the primary short entry.

        Prefer Long 1 still open. If Long 1 already TP'd / trailed off while the short is
        still underwater, still allow Long 2 so a continued pump is not left unhedged.
        """
        if not RECOVERY_HEDGES_ENABLED:
            return False
        if not coin.short or coin.short_was_closed:
            return False
        if coin.long2 is not None or coin.long2_was_closed:
            return False
        if not self._exchange_has_short(coin.symbol):
            log.warning("scanner LONG2 blocked %s: no exchange short", coin.symbol)
            return False
        # If exchange already holds ~2 recovery partitions, split/adopt — do not open a 3rd.
        if self._exchange_long_covers_recovery(coin, legs=2):
            log.info("scanner LONG2 skipped %s: exchange LONG already covers Long1+Long2", coin.symbol)
            if coin.long1 is None or coin.long2 is None:
                self._adopt_symbol_from_exchange(coin)
            return False
        if coin.long1 is not None:
            if not self._exchange_has_long(coin.symbol):
                log.warning("scanner LONG2 blocked %s: no exchange long1", coin.symbol)
                return False
            if not self._long1_settle_elapsed(coin):
                return False
        elif not coin.long1_was_closed:
            # Long 1 never armed — wait for the +2% Long 1 first (ordered recovery).
            return False
        live_adv = self._short_adverse_pct(coin)
        if live_adv > coin.short_adverse_peak_pct:
            coin.short_adverse_peak_pct = live_adv
        if live_adv >= PAIR_INVALIDATION_PCT:
            return False
        if live_adv < LONG2_ADVERSE_PCT:
            return False
        return True

    def _hedge_episode_active(self, coin: CoinStrategy) -> bool:
        """True once the short entered Long1 territory or a recovery hedge is/was live."""
        if coin.long1 is not None or coin.long2 is not None:
            return True
        if coin.long1_was_closed or coin.long2_was_closed:
            return True
        return float(coin.short_adverse_peak_pct or 0.0) + 1e-12 >= LONG1_ADVERSE_PCT

    def _hedged_hold_expired(self, coin: CoinStrategy) -> bool:
        if HEDGED_MAX_HOLD_MS <= 0 or not coin.short or not coin.short_opened_ms:
            return False
        if not self._hedge_episode_active(coin):
            return False
        return int(time.time() * 1000) - int(coin.short_opened_ms) >= HEDGED_MAX_HOLD_MS

    def _solo_hedge_exit_allowed(self, coin: CoinStrategy) -> bool:
        """Solo Long1/Long2 TP/pullback only before a hedge episode while short is green.

        Once adverse ≥ +2% or a hedge is/was open, hedges stay paired until rescue /
        smart-exit / invalidation / short TP-trail flatten. Stops L1 dump → naked short → INVALIDATION.
        """
        if not coin.short:
            return True
        if self._short_underwater(coin):
            return False
        if self._hedge_episode_active(coin):
            return False
        return True

    def _recovery_still_eligible(self, coin: CoinStrategy) -> bool:
        """True while the short can still arm Long 1 and/or Long 2 on a pump."""
        if not coin.short or coin.short_was_closed:
            return False
        if coin.long1 is None and not coin.long1_was_closed:
            return True
        if coin.long2 is None and not coin.long2_was_closed:
            return True
        return False

    def _exit_cost_buffer_usd(self) -> float:
        return max(0.0, self._partition_usd * clamp_exit_cost_pct(EXIT_COST_BUFFER_PCT) / 100.0)

    def _effective_pullback_pct(self) -> float:
        """Primary short trail — floored so it can never become a hard stop."""
        return clamp_pullback_pct(SHORT_TRAIL_PULLBACK_PCT)

    def _effective_pullback_mfe_pct(self) -> float:
        return clamp_pullback_mfe_pct(SHORT_TRAIL_MIN_MFE_PCT)

    def _effective_long_pullback_pct(self) -> float:
        """Recovery Long 1 / Long 2 peak retrace — only used when short is already in profit."""
        return max(0.05, float(LONG_HEDGE_PULLBACK_PCT))

    def _effective_smart_exit_pct(self) -> float:
        return clamp_smart_exit_pct(SMART_EXIT_NET_PCT)

    def _short_underwater(self, coin: CoinStrategy, price: float | None = None) -> bool:
        """True when mark is at/above the primary short entry (short losing)."""
        if not coin.short:
            return False
        px = float(price if price is not None else coin.price or 0.0)
        return px >= float(coin.short.entry) - 1e-12

    def _rescue_buffer_usd(self) -> float:
        return max(0.0, self._partition_usd * HEDGE_RESCUE_BUFFER_PCT / 100.0)

    def _hedge_rescue_ready(self, coin: CoinStrategy, price: float) -> bool:
        """Long unrealized covers short loss + buffer → flatten the whole pair."""
        if not coin.short or not (coin.long1 or coin.long2):
            return False
        short_pnl = self._leg_pnl(coin.short, price)
        if short_pnl >= 0:
            return False
        long_pnl = 0.0
        if coin.long1:
            long_pnl += self._leg_pnl(coin.long1, price)
        if coin.long2:
            long_pnl += self._leg_pnl(coin.long2, price)
        return long_pnl >= (-short_pnl) + self._rescue_buffer_usd()

    def _pair_invalidation_hit(self, coin: CoinStrategy) -> bool:
        """Hard circuit breaker from short entry — caps naked-short and failed-fade bleed."""
        if not coin.short:
            return False
        return self._short_adverse_pct(coin) >= PAIR_INVALIDATION_PCT

    def _try_close_hedge_leg(self, coin: CoinStrategy, leg_name: str, reason: str) -> None:
        """
        Independent hedge exit only before a hedge episode and while short is in profit.
        While underwater → flatten the full pair. After Long1 territory → keep hedges paired.
        """
        if coin.short and self._short_underwater(coin):
            log.info(
                "scanner %s paired hold blocks solo %s — flattening pair",
                coin.symbol,
                reason,
            )
            self._close_all(coin, f"{reason}_PAIR_FLATTEN")
            return
        if coin.short and not self._solo_hedge_exit_allowed(coin):
            log.info(
                "scanner %s paired hold keeps %s — hedge episode active (no solo dump)",
                coin.symbol,
                reason,
            )
            return
        self._close_leg(coin, leg_name, reason=reason)

    def _short_pullback_allowed(self, coin: CoinStrategy, price: float) -> bool:
        """Trail the short only after profitable MFE — never act as a hard stop above entry."""
        if not coin.short or coin.short_trough_price is None:
            return False
        entry = float(coin.short.entry or 0)
        trough = float(coin.short_trough_price or 0)
        if entry <= 0 or trough <= 0 or price <= 0:
            return False
        # Must still be in profit vs entry (otherwise this is a stop, not a trail).
        if price >= entry:
            return False
        # Do not trail-scratch a naked short while Long 1 / Long 2 can still arm.
        if self._recovery_still_eligible(coin) and coin.long1 is None and coin.long2 is None:
            return False
        mfe_pct = ((entry - trough) / entry) * 100.0
        if mfe_pct < self._effective_pullback_mfe_pct():
            return False
        bounce_pct = ((price - trough) / trough) * 100.0
        if bounce_pct < self._effective_pullback_pct():
            return False
        # Keep the short open while recovery longs are still underwater.
        if coin.long1 or coin.long2:
            if not self._hedged_short_exit_net_ok(coin):
                return False
        return True

    def _hedged_short_exit_net_ok(self, coin: CoinStrategy) -> bool:
        """
        Hedged SHORT_TP / SHORT_PULLBACK may flatten only when episode net clears costs.

        Mirrors Sep SMART_EXIT discipline: never nuke L1/L2 into a net-red book just
        because the naked short mark hit -2.5%. Naked shorts (no hedges) always OK.
        """
        if not (coin.long1 or coin.long2):
            return True
        return float(coin.unrealized_pnl or 0.0) >= self._exit_cost_buffer_usd()

    def _long_hedge_pullback_pct(self, peak: float, price: float) -> float:
        if peak <= 0 or price <= 0:
            return 0.0
        return ((peak - price) / peak) * 100.0

    def _short_settle_elapsed(self, coin: CoinStrategy) -> bool:
        if LONG_ENTRY_DELAY_MS <= 0:
            return True
        if not coin.short_opened_ms:
            return False
        return int(time.time() * 1000) - coin.short_opened_ms >= LONG_ENTRY_DELAY_MS

    def _long1_settle_elapsed(self, coin: CoinStrategy) -> bool:
        if LONG_ENTRY_DELAY_MS <= 0:
            return True
        if not coin.long1_opened_ms:
            return False
        return int(time.time() * 1000) - coin.long1_opened_ms >= LONG_ENTRY_DELAY_MS

    def _mark_long1_opened(self, coin: CoinStrategy, symbol: str) -> None:
        if not coin.long1_opened_ms:
            coin.long1_opened_ms = int(time.time() * 1000)
        sym = symbol.upper()
        if getattr(self._connector.cfg, "paper", False):
            return
        if self._exchange_has_long(sym):
            return
        try:
            self._connector.invalidate_positions_cache()
        except Exception:
            pass

    def _mark_long2_opened(self, coin: CoinStrategy) -> None:
        if not coin.long2_opened_ms:
            coin.long2_opened_ms = int(time.time() * 1000)

    def _mark_short_opened(self, coin: CoinStrategy, symbol: str) -> None:
        if not coin.short_opened_ms:
            coin.short_opened_ms = int(time.time() * 1000)
        sym = symbol.upper()
        if getattr(self._connector.cfg, "paper", False):
            return
        if self._exchange_has_short(sym):
            return
        try:
            self._connector.invalidate_positions_cache()
        except Exception:
            pass

    def _close_backoff_active(self, symbol: str) -> bool:
        until = int(self._close_fail_ms.get(symbol.upper()) or 0)
        return until > int(time.time() * 1000)

    def _note_close_failure(self, symbol: str, reason: str = "") -> None:
        sym = symbol.upper()
        n = int(self._close_fail_count.get(sym) or 0) + 1
        self._close_fail_count[sym] = n
        delay_ms = int(min(CLOSE_BACKOFF_MAX_MS, CLOSE_BACKOFF_BASE_MS * (2 ** (n - 1))))
        self._close_fail_ms[sym] = int(time.time() * 1000) + delay_ms
        log.warning(
            "scanner close backoff %s for %sms (fail #%s) reason=%s",
            sym,
            delay_ms,
            n,
            reason or "close_failed",
        )

    def _clear_close_backoff(self, symbol: str) -> None:
        sym = symbol.upper()
        self._close_fail_ms.pop(sym, None)
        self._close_fail_count.pop(sym, None)

    def _cancel_symbol_orders(self, symbol: str) -> None:
        if not hasattr(self._connector, "cancel_all_orders"):
            return
        try:
            self._connector.cancel_all_orders(symbol.upper())
        except Exception as e:
            log.warning("cancel orders %s: %s", symbol, e)

    def _place_leg_exchange_tp(self, coin: CoinStrategy, leg: LegPosition | None) -> None:
        if not leg or not leg.tp_price or leg.qty <= 0:
            return
        if getattr(self._connector.cfg, "paper", False):
            return
        if not hasattr(self._connector, "place_tp_market"):
            return
        try:
            self._connector.place_tp_market(
                coin.symbol,
                leg.side,
                float(leg.tp_price),
                float(leg.qty),
                client_id=f"scn_tp_{leg.magic}_{int(time.time() * 1000) % 1_000_000}",
            )
        except Exception as e:
            log.warning("re-place TP %s magic=%s: %s", coin.symbol, leg.magic, e)

    def _refresh_exchange_tps(self, coin: CoinStrategy) -> None:
        """After any partial close — wipe resting algos and re-arm remaining legs."""
        self._cancel_symbol_orders(coin.symbol)
        self._place_leg_exchange_tp(coin, coin.short)
        self._place_leg_exchange_tp(coin, coin.long1)
        self._place_leg_exchange_tp(coin, coin.long2)

    def _locked_short_notional_usd(self) -> float:
        """Sep23 short target notional: $100 × 50% × 5x = $250."""
        self._force_locked_partition_usd(persist=False)
        return float(self._partition_usd) * float(self._short_pct) / 100.0 * float(SHORT_LEVERAGE)

    def _short_notional_within_partition(self, qty: float, entry: float) -> bool:
        """Refuse AAVE-class oversize adopt into the scanner (manual bomb → managed leak)."""
        px = float(entry or 0)
        q = float(qty or 0)
        if px <= 0 or q <= 0:
            return False
        cap = self._locked_short_notional_usd() * float(MAX_ADOPT_SHORT_NOTIONAL_MULT)
        return (q * px) <= cap + 1.0

    def _adopt_exchange_short(
        self,
        coin: CoinStrategy,
        symbol: str,
        fallback_qty: float,
        fallback_entry: float,
        tp: float,
    ) -> bool:
        """Recover primary short state when Binance filled but ACK was lost / duplicate blocked."""
        sym = symbol.upper()
        leg = self._exchange_short_leg(sym)
        if not leg:
            return False
        fill = float(leg.get("price_open") or fallback_entry or coin.price or 0)
        qty = float(leg.get("volume") or fallback_qty or 0)
        if fill <= 0 or qty <= 1e-12:
            return False
        if not self._short_notional_within_partition(qty, fill):
            log.warning(
                "scanner adopt SHORT refused %s — notional %.2f exceeds locked short cap %.2f "
                "(manual/external oversize; not managed)",
                sym,
                qty * fill,
                self._locked_short_notional_usd() * MAX_ADOPT_SHORT_NOTIONAL_MULT,
            )
            return False
        coin.short = LegPosition("SELL", fill, qty, SHORT_LEVERAGE, MAGIC_SHORT, tp)
        coin.status = STATUS_SHORT
        coin.short_trough_price = fill
        coin.short_adverse_peak_pct = 0.0
        self._mark_short_opened(coin, sym)
        self._last_exec_error = None
        self._emit_signal(coin, "entered")
        log.info("scanner adopted exchange SHORT %s qty=%s @ %s", sym, qty, fill)
        return True

    def _adopt_exchange_long1(
        self,
        coin: CoinStrategy,
        symbol: str,
        fallback_qty: float,
        fallback_entry: float,
        tp: float,
    ) -> bool:
        """Adopt recovery Long 1 — only legal while the primary short exists."""
        sym = symbol.upper()
        if not coin.short and not self._exchange_has_short(sym):
            log.warning("scanner adopt LONG1 blocked %s: no exchange short", sym)
            return False
        leg = self._exchange_long_leg(sym)
        if not leg:
            return False
        fill = float(leg.get("price_open") or fallback_entry or coin.price or 0)
        qty = float(leg.get("volume") or fallback_qty or 0)
        # Never attribute Long 2 volume to Long 1 — that inflates close qty and wipes siblings.
        if coin.long2 is not None:
            qty = max(0.0, qty - float(coin.long2.qty or 0))
        if fill <= 0 or qty <= 1e-12:
            return False
        coin.long1 = LegPosition("BUY", fill, qty, LONG1_LEVERAGE, MAGIC_LONG1, tp)
        coin.status = STATUS_LONG1
        coin.long1_peak_price = fill
        coin.long1_was_closed = False
        self._mark_long1_opened(coin, sym)
        self._last_exec_error = None
        self._emit_signal(coin, "long1_entered")
        log.info("scanner adopted exchange LONG1 %s qty=%s @ %s", sym, qty, fill)
        return True

    def _adopt_symbol_from_exchange(self, coin: CoinStrategy) -> tuple[int, int]:
        """
        Adopt the live exchange pair for one symbol into scanner state.

        Short-first: the SHORT leg is adopted before any long, and longs are only adopted
        once the short exists. Never opens anything — pure state recovery so `_manage_positions`
        (Long 1 arming, SHORT_TP) starts running again after a restart.
        Returns (adopted_shorts, adopted_longs).
        """
        sym = coin.symbol.upper()
        shorts = 0
        longs = 0
        if getattr(self._connector.cfg, "paper", False):
            return 0, 0
        if coin.short is None and self._exchange_has_short(sym):
            leg = self._exchange_short_leg(sym) or {}
            entry = float(leg.get("price_open") or 0) or float(coin.price or 0)
            qty = float(leg.get("volume") or 0)
            if entry > 0:
                tp = entry * (1.0 - SHORT_TP_PCT / 100.0)
                if self._adopt_exchange_short(coin, sym, qty, entry, tp):
                    shorts = 1
        if not coin.short:
            return shorts, longs
        if coin.long1 is None and coin.long2 is None and self._exchange_has_long(sym):
            long_leg = self._exchange_long_leg(sym) or {}
            l_entry = float(long_leg.get("price_open") or 0) or float(coin.price or 0)
            l_qty = float(long_leg.get("volume") or 0)
            if l_entry > 0 and l_qty > 1e-12:
                l1_expected = self._qty_for(sym, l_entry, LONG1_LEVERAGE, self._long1_pct)
                adverse = self._short_adverse_pct(coin)
                # One-partition long past +4%: prefer Long 2 (Long 1 already done).
                as_long2_only = (
                    l1_expected > 0
                    and l_qty <= l1_expected * 1.25
                    and adverse >= LONG2_ADVERSE_PCT
                )
                if as_long2_only:
                    coin.long1_was_closed = True
                    tp2 = l_entry * (1.0 + LONG_TP_PCT / 100.0)
                    if self._adopt_exchange_long2(coin, sym, l_qty, l_entry, tp2):
                        longs += 1
                else:
                    tp1 = l_entry * (1.0 + LONG_TP_PCT / 100.0)
                    if self._adopt_exchange_long1(coin, sym, l_qty, l_entry, tp1):
                        longs += 1
                        # Always split a 2-partition LONG before manage can open another Long2.
                        if l1_expected > 0 and l_qty > l1_expected * 1.2 and coin.long2 is None:
                            coin.long1.qty = min(float(coin.long1.qty or l_qty), l1_expected)
                            remainder = max(0.0, l_qty - float(coin.long1.qty or 0))
                            tp2 = l_entry * (1.0 + LONG_TP_PCT / 100.0)
                            if remainder > 1e-12 and self._adopt_exchange_long2(
                                coin, sym, remainder, l_entry, tp2
                            ):
                                longs += 1
                            else:
                                # Keep full qty on Long1 if Long2 adopt failed — better than opening a 3rd leg.
                                coin.long1.qty = l_qty
                                log.warning(
                                    "scanner %s adopt split failed — keeping combined long on Long1 qty=%s",
                                    sym,
                                    l_qty,
                                )
        elif coin.long1 is None and coin.long2 is not None and self._exchange_has_long(sym):
            # Long 2 already in memory — adopt residual as Long 1 only.
            long_leg = self._exchange_long_leg(sym) or {}
            l_entry = float(long_leg.get("price_open") or 0) or float(coin.price or 0)
            l_qty = float(long_leg.get("volume") or 0)
            residual = max(0.0, l_qty - float(coin.long2.qty or 0))
            if residual > 1e-12:
                tp1 = l_entry * (1.0 + LONG_TP_PCT / 100.0)
                if self._adopt_exchange_long1(coin, sym, residual, l_entry, tp1):
                    longs += 1
        return shorts, longs

    def adopt_open_strategies_from_exchange(self) -> dict[str, Any]:
        """
        Restart recovery: adopt every live exchange position the scanner has forgotten.

        Without this a restart leaves an open SHORT with coin.short=None and status
        Scanning, so Long 1 / SHORT_TP never run for that symbol.
        """
        with self._lock:
            out: dict[str, Any] = {"adopted_shorts": 0, "adopted_longs": 0, "symbols": []}
            if getattr(self._connector.cfg, "paper", False):
                return out
            try:
                positions = self._exchange_positions()
            except Exception as e:
                log.warning("adopt_open_strategies positions: %s", e)
                return out
            symbols = sorted(
                {
                    str(p.get("symbol") or "").upper()
                    for p in positions
                    if str(p.get("symbol") or "") and float(p.get("volume") or 0) > 1e-12
                }
            )
            for sym in symbols:
                if not self._exchange_has_short(sym):
                    continue
                coin = self._coins.get(sym)
                if not coin:
                    coin = CoinStrategy(symbol=sym)
                    self._coins[sym] = coin
                if sym.endswith("USDT"):
                    self._symbols_usdt.add(sym)
                try:
                    shorts, longs = self._adopt_symbol_from_exchange(coin)
                except Exception as e:
                    log.warning("adopt %s: %s", sym, e)
                    continue
                if shorts or longs:
                    out["adopted_shorts"] += shorts
                    out["adopted_longs"] += longs
                    out["symbols"].append(sym)
            return out

    def _recover_primary_short_entry(
        self,
        coin: CoinStrategy,
        symbol: str,
        fallback_qty: float,
        fallback_entry: float,
        tp: float,
    ) -> bool:
        """After fill/duplicate/in_flight — sync scanner state from exchange; never re-send."""
        sym = symbol.upper()
        try:
            self._connector.invalidate_positions_cache()
        except Exception:
            pass
        if self._adopt_exchange_short(coin, sym, fallback_qty, fallback_entry, tp):
            coin.submitted_entry_signal_id = coin.submitted_entry_signal_id or f"{sym}_SHORT_{coin.entry_signal_key}"
            return True
        if self._exchange_has_short(sym):
            return self._adopt_exchange_short(coin, sym, fallback_qty, fallback_entry, tp)
        return False

    def _recover_long1_entry(
        self,
        coin: CoinStrategy,
        symbol: str,
        fallback_qty: float,
        fallback_entry: float,
        tp: float,
    ) -> bool:
        sym = symbol.upper()
        try:
            self._connector.invalidate_positions_cache()
        except Exception:
            pass
        if self._adopt_exchange_long1(coin, sym, fallback_qty, fallback_entry, tp):
            coin.submitted_long1_signal_id = coin.submitted_long1_signal_id or f"{sym}_LONG1_{coin.entry_signal_key}"
            return True
        if self._exchange_has_long(sym):
            return self._adopt_exchange_long1(coin, sym, fallback_qty, fallback_entry, tp)
        return False

    def _adopt_exchange_long2(
        self,
        coin: CoinStrategy,
        symbol: str,
        fallback_qty: float,
        fallback_entry: float,
        tp: float,
    ) -> bool:
        """Adopt Long 2 from exchange long volume beyond Long 1 (best-effort)."""
        sym = symbol.upper()
        if not coin.short:
            return False
        # Long 2 alone is legal after Long 1 already closed (or when classifying a +4% residual).
        if coin.long1 is None and not coin.long1_was_closed:
            return False
        if coin.long2 is not None:
            return True
        leg = self._exchange_long_leg(sym)
        if not leg and float(fallback_qty or 0) <= 1e-12:
            return False
        fill = float((leg or {}).get("price_open") or fallback_entry or coin.price or 0)
        qty = float((leg or {}).get("volume") or 0)
        long1_qty = float(coin.long1.qty or 0) if coin.long1 else 0.0
        # If total long qty is materially larger than Long 1, treat the remainder as Long 2.
        extra = max(0.0, qty - long1_qty) if qty > 1e-12 else 0.0
        use_qty = extra if extra > 1e-12 else float(fallback_qty or 0)
        if fill <= 0 or use_qty <= 1e-12:
            return False
        coin.long2 = LegPosition("BUY", fill, use_qty, LONG2_LEVERAGE, MAGIC_LONG2, tp)
        coin.long2_peak_price = fill
        coin.long2_was_closed = False
        coin.status = STATUS_LONG2
        self._mark_long2_opened(coin)
        self._last_exec_error = None
        self._emit_signal(coin, "long2_entered")
        log.info("scanner adopted exchange LONG2 %s qty=%s @ %s", sym, use_qty, fill)
        return True

    def _recover_long2_entry(
        self,
        coin: CoinStrategy,
        symbol: str,
        fallback_qty: float,
        fallback_entry: float,
        tp: float,
    ) -> bool:
        sym = symbol.upper()
        try:
            self._connector.invalidate_positions_cache()
        except Exception:
            pass
        # Long 1 alone on the exchange is not a Long 2 fill. Adopting it booked a hedge that
        # did not exist and stopped the real one from ever being sent.
        if not self._exchange_shows_long2(coin, fallback_qty):
            return False
        if self._adopt_exchange_long2(coin, sym, fallback_qty, fallback_entry, tp):
            coin.submitted_long2_signal_id = coin.submitted_long2_signal_id or f"{sym}_LONG2_{coin.entry_signal_key}"
            return True
        return False

    def _exchange_shows_long2(self, coin: CoinStrategy, wanted_qty: float) -> bool:
        leg = self._exchange_long_leg(coin.symbol)
        total = float((leg or {}).get("volume") or 0)
        long1_qty = float(coin.long1.qty or 0) if coin.long1 else 0.0
        return total - long1_qty > max(1e-12, 0.02 * float(wanted_qty or 0))

    def _clear_stale_submit(self, coin: CoinStrategy, which: str) -> bool:
        """Clear sticky submit only when stale and exchange confirms flat for that leg."""
        if (coin.symbol, which) not in self._resend_after_ttl:
            return False
        cleared = self._clear_stale_submit_checked(coin, which)
        if cleared:
            self._resend_after_ttl.discard((coin.symbol, which))
        return cleared

    def _clear_stale_submit_checked(self, coin: CoinStrategy, which: str) -> bool:
        now = int(time.time() * 1000)
        if which == "entry":
            if not coin.submitted_entry_signal_id or coin.short:
                return False
            if coin.entry_submit_ms and now - coin.entry_submit_ms < SUBMIT_STALE_MS:
                return False
            # A resend needs proof. The sticky book can still say flat after a late fill.
            live = self._fresh_leg_volumes(coin.symbol)
            if live is None or live[0] > 1e-12:
                return False
            coin.submitted_entry_signal_id = ""
            coin.entry_submit_ms = 0
            return True
        if which == "long1":
            if not coin.submitted_long1_signal_id or coin.long1:
                return False
            if coin.long1_submit_ms and now - coin.long1_submit_ms < SUBMIT_STALE_MS:
                return False
            live = self._fresh_leg_volumes(coin.symbol)
            if live is None or live[1] > 1e-12:
                return False
            coin.submitted_long1_signal_id = ""
            coin.long1_submit_ms = 0
            return True
        if which == "long2":
            if not coin.submitted_long2_signal_id or coin.long2:
                return False
            if coin.long2_submit_ms and now - coin.long2_submit_ms < SUBMIT_STALE_MS:
                return False
            live = self._fresh_leg_volumes(coin.symbol)
            if live is None or self._exchange_shows_long2(coin, 0.0):
                return False
            coin.submitted_long2_signal_id = ""
            coin.long2_submit_ms = 0
            return True
        return False

    def set_exec_enabled(self, enabled: bool) -> None:
        """App emergency stop / resume — blocks new entries; closes still allowed."""
        halted = not enabled
        if self._user_exec_halted == halted:
            return
        self._user_exec_halted = halted
        self.invalidate_session_cache()
        self._persist_risk_config()
        can_exec, block = self._order_session_ok()
        log.info(
            "scanner set_exec_enabled(%s) user_halted=%s can_execute=%s block=%s",
            enabled,
            self._user_exec_halted,
            can_exec,
            block or "none",
        )

    def invalidate_session_cache(self) -> None:
        self._session_ok_cache = None

    def push_snapshot_now(self) -> None:
        """Force immediate WS/REST snapshot — call right after Binance login so exec shows armed."""
        self.invalidate_session_cache()
        self._last_broadcast = 0.0
        self._maybe_broadcast()

    def _session_connected(self) -> tuple[bool, str]:
        if getattr(self._connector.cfg, "paper", False):
            return True, ""
        if not self._connector.cfg.api_key:
            return False, "api_key_missing"
        if getattr(self._connector, "_connected", False):
            return True, ""
        # Keys configured but flag stale — one lightweight refresh (skip ping).
        try:
            snap = self._connector.status_snapshot(skip_ping=True)
            if snap.get("connected"):
                self._connector._connected = True
                return True, ""
            err = snap.get("error")
            if err:
                return False, str(err)[:120]
        except Exception as e:
            log.warning("session_connected status check: %s", e)
        return False, "binance_not_logged_in"

    def _order_session_ok(self) -> tuple[bool, str]:
        now = time.time()
        if self._session_ok_cache and now - self._session_ok_cache[0] < 0.05:
            return self._session_ok_cache[1]
        blocked, reason = _exec_env_blocked()
        if blocked:
            result = (False, reason)
        elif self._user_exec_halted:
            result = (False, "EMERGENCY_STOP")
        elif risk_guard_state().get("halted"):
            result = (False, f"RISK_HALT: {risk_guard_state().get('reason') or 'risk guardian'}")
        else:
            cool = 0.0
            try:
                cool = float(getattr(self._connector, "rest_cooling_left", lambda: 0.0)() or 0.0)
            except Exception:
                cool = 0.0
            if cool > 0.25:
                reason_cool = getattr(self._connector, "_rest_cool_reason", "") or "418"
                result = (False, f"REST cooling ({reason_cool}) {cool:.0f}s")
            else:
                result = self._session_connected()
        self._session_ok_cache = (now, result)
        return result

    def _entry_qualify_pct(self, coin: CoinStrategy) -> float:
        """Entry uses 15m rolling % only — coin must jump >=5% on 15m before retrace entry."""
        if ENTRY_TIMEFRAME == "15m":
            return coin.pct_15m
        if ENTRY_TIMEFRAME == "5m":
            return coin.pct_5m
        if ENTRY_TIMEFRAME == "3m":
            return coin.pct_3m
        if ENTRY_TIMEFRAME == "1m":
            return coin.pct_1m
        return coin.pct_15m

    def _live_entry_ok(self, coin: CoinStrategy) -> bool:
        return self._entry_qualify_pct(coin) >= MIN_LIVE_ENTRY_PCT

    def _retrace_entry_ok(self, coin: CoinStrategy) -> bool:
        r = float(coin.retrace_pct or 0.0)
        return RETRACE_ENTRY_PCT <= r <= MAX_RETRACE_ENTRY_PCT

    def _pump_still_alive(self, coin: CoinStrategy) -> bool:
        """Block late entries where latched pump already died on the live 15m window."""
        peak = float(coin.qualifying_pct or 0.0)
        live = self._entry_qualify_pct(coin)
        if peak < GAIN_THRESHOLD_PCT:
            return False
        floor = max(MIN_LIVE_ENTRY_PCT, peak * max(0.2, min(0.9, MIN_LIVE_VS_LATCH_FRAC)))
        return live >= floor

    def _liquidity_ok(self, coin: CoinStrategy) -> bool:
        """Reject illiquid names before they can grab the one-trade slot.

        Strategy thresholds unchanged. Floor is 24h quote volume in USDT.
        If the volume map has never landed, allow (boot) — once ready, enforce.
        """
        if MIN_QUOTE_VOL_24H <= 0:
            return True
        vol = float(coin.quote_vol_24h or 0.0)
        if not self._volume_map_ready and vol <= 0:
            return True
        if vol + 1e-9 >= MIN_QUOTE_VOL_24H:
            return True
        now_ms = int(time.time() * 1000)
        last = int(self._liquidity_skip_log_ms.get(coin.symbol) or 0)
        if now_ms - last >= SKIP_LOG_EVERY_MS:
            self._liquidity_skip_log_ms[coin.symbol] = now_ms
            log.info(
                "scanner liquidity skip %s vol24h=%.0f < min=%.0f",
                coin.symbol,
                vol,
                MIN_QUOTE_VOL_24H,
            )
        return False

    def market_stats_age_s(self) -> float | None:
        """Seconds since the 24h % map last landed; None before the first one."""
        at = float(getattr(self, "_market_stats_at", 0.0) or 0.0)
        return round(time.time() - at, 1) if at else None

    def _24h_band_ok(self, coin: CoinStrategy) -> bool:
        """Optional 24h % gate. Off when min/max are the unbounded defaults."""
        lo = float(MIN_PCT_24H)
        hi = float(MAX_PCT_24H)
        if lo <= -1e8 and hi >= 1e8:
            return True
        # The band is only as good as its data: entries were taken on 24h figures hours old.
        age = self.market_stats_age_s()
        if age is not None and age > MARKET_STATS_MAX_AGE_S:
            now_ms = int(time.time() * 1000)
            if now_ms - int(getattr(self, "_stale_stats_log_ms", 0) or 0) >= 300_000:
                self._stale_stats_log_ms = now_ms
                log.warning("24h stats are %.0fs old — new entries held until they refresh", age)
            return False
        ch = float(coin.pct_24h or 0.0)
        if lo - 1e-9 <= ch <= hi + 1e-9:
            return True
        now_ms = int(time.time() * 1000)
        skip_log = getattr(self, "_band_skip_log_ms", None)
        if skip_log is None:
            skip_log = {}
            self._band_skip_log_ms = skip_log
        last = int(skip_log.get(coin.symbol) or 0)
        if now_ms - last >= SKIP_LOG_EVERY_MS:
            skip_log[coin.symbol] = now_ms
            log.info(
                "scanner 24h-band skip %s pct24h=%.2f not in [%.1f, %.1f]",
                coin.symbol,
                ch,
                lo,
                hi,
            )
        return False

    def _entry_signal_ok(self, coin: CoinStrategy) -> bool:
        latched = (coin.qualifying_pct or 0.0) >= GAIN_THRESHOLD_PCT
        return (
            latched
            and self._liquidity_ok(coin)
            and self._24h_band_ok(coin)
            and self._live_entry_ok(coin)
            and self._retrace_entry_ok(coin)
            and self._pump_still_alive(coin)
        )

    def _in_entry_cooldown(self, symbol: str) -> bool:
        now_ms = int(time.time() * 1000)
        until = int(self._entry_cooldown_until_ms.get(symbol.upper()) or 0)
        if until > now_ms:
            return True
        blocks = risk_guard_state().get("symbol_blocks") or {}
        try:
            return int((blocks.get(symbol.upper()) or {}).get("until_ms") or 0) > now_ms
        except (AttributeError, TypeError, ValueError):
            return False

    def _cooldown_ms_for_reason(self, reason: str) -> int:
        """Longer cool after failed hedge episodes; keep default after clean SHORT_TP."""
        r = (reason or "").upper()
        if "INVALIDATION" in r:
            return max(ENTRY_COOLDOWN_MS, INVALIDATION_COOLDOWN_MS)
        if any(
            x in r
            for x in (
                "ORPHAN",
                "SHORT_GONE",
                "NAKED_LEVERAGE_LOCK",
                "RESCUE",
                "PAIR_FLATTEN",
                "PAIR_TIME",
                "ORPHAN_RECOVERY",
            )
        ):
            return max(ENTRY_COOLDOWN_MS, EPISODE_COOLDOWN_MS)
        return max(0, ENTRY_COOLDOWN_MS)

    def _arm_entry_cooldown(self, symbol: str, reason: str = "") -> None:
        cool_ms = self._cooldown_ms_for_reason(reason)
        if cool_ms <= 0:
            return
        sym = symbol.upper()
        until = int(time.time() * 1000) + cool_ms
        prev = int(self._entry_cooldown_until_ms.get(sym) or 0)
        if until > prev:
            self._entry_cooldown_until_ms[sym] = until
            self._persist_entry_cooldowns()
        log.info(
            "scanner entry cooldown %s for %ss reason=%s",
            sym,
            cool_ms // 1000,
            reason or "flatten",
        )

    def reset_after_external_flatten(self, symbols: list[str] | None = None) -> dict[str, Any]:
        """Sync reset after desk/API close-all — stop instant re-entry on the same dead pump."""
        with self._lock:
            target = {s.upper() for s in (symbols or []) if s}
            reset: list[str] = []
            for sym, coin in list(self._coins.items()):
                if target and sym not in target:
                    continue
                if coin.long1 or coin.short or coin.long2 or coin.status in (
                    STATUS_PENDING,
                    STATUS_SHORT,
                    STATUS_LONG1,
                    STATUS_LONG2,
                ):
                    self._reset_coin_state(coin)
                    self._arm_entry_cooldown(sym, "external_flatten")
                    self._in_flight.discard(sym)
                    reset.append(sym)
            # Also cool down explicitly closed symbols even if scanner state was already empty.
            for sym in target:
                if sym not in reset:
                    self._arm_entry_cooldown(sym, "external_flatten")
            return {"ok": True, "reset": reset}

    def _demote_stale_pending(self, coin: CoinStrategy) -> None:
        """Drop pending queue rows whose pump died or dump already finished."""
        if coin.status != STATUS_PENDING or coin.short:
            return
        # Do not wipe sticky submit if exchange already has a short (ACK may be late).
        if coin.submitted_entry_signal_id and self._exchange_has_short(coin.symbol):
            return
        # While another pair is open, keep queued qualifiers — only drop if dump already finished.
        # Live < min is re-checked at fire time so we do not miss entries stuck behind one-trade.
        if self._has_open_strategy():
            if float(coin.retrace_pct or 0.0) > MAX_RETRACE_ENTRY_PCT:
                coin.status = STATUS_WATCHING
                coin.qualifying_pct = 0.0
                coin.entry_signal_key = ""
            return
        if not self._live_entry_ok(coin) or float(coin.retrace_pct or 0.0) > MAX_RETRACE_ENTRY_PCT:
            coin.status = STATUS_WATCHING
            coin.qualifying_pct = 0.0
            coin.entry_signal_key = ""
            # Keep sticky submit ids briefly so a late fill can still recover.
            if not coin.submitted_entry_signal_id:
                coin.submitted_entry_signal_id = ""
                coin.entry_submit_ms = 0
            coin.submitted_long1_signal_id = ""
            coin.submitted_long2_signal_id = ""
            coin.long1_submit_ms = 0
            coin.long2_submit_ms = 0

    def _apply_partition_guards(self, *, persist: bool = False) -> bool:
        """Clamp live risk knobs so out-of-policy sizing cannot stick (env/UI/JSON)."""
        short_pct, l1, l2, changed = sanitize_partitions(
            self._short_pct, self._long1_pct, self._long2_pct
        )
        if changed or is_toxic_legacy_sizing(self._short_pct, self._long1_pct, self._long2_pct):
            log.warning(
                "scanner risk sanitized short=%s%% long1=%s%% long2=%s%% (was %s/%s/%s)",
                short_pct,
                l1,
                l2,
                self._short_pct,
                self._long1_pct,
                self._long2_pct,
            )
            self._short_pct = short_pct
            self._long1_pct = l1
            self._long2_pct = l2
            if persist:
                self._persist_risk_config()
            return True
        self._short_pct = short_pct
        self._long1_pct = l1
        self._long2_pct = l2
        return changed

    def _force_locked_partition_usd(self, *, persist: bool = False) -> bool:
        """Sep 23–25: always $100 — survive risk file, UI, and mainnet/testnet login."""
        if abs(float(self._partition_usd) - LOCKED_PARTITION_USD) < 1e-9:
            return False
        log.warning(
            "forcing locked partition $%s (was $%s) — Sep23-25 baseline",
            LOCKED_PARTITION_USD,
            self._partition_usd,
        )
        self._partition_usd = float(LOCKED_PARTITION_USD)
        if persist:
            self._persist_risk_config()
        return True

    def _persist_risk_config(self) -> None:
        # Never write toxic values to disk.
        self._short_pct, self._long1_pct, self._long2_pct, _ = sanitize_partitions(
            self._short_pct, self._long1_pct, self._long2_pct
        )
        self._partition_usd = float(LOCKED_PARTITION_USD)
        payload = {
            "partition_usd": self._partition_usd,
            "short_pct": self._short_pct,
            "long1_pct": self._long1_pct,
            "long2_pct": self._long2_pct,
            "locked": True,
            "partition_usd_locked": True,
            "exec_halted": self._user_exec_halted,
        }
        try:
            path = RISK_CONFIG_PATH
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
            os.replace(tmp, path)
        except Exception as e:
            log.warning("persist risk config: %s", e)

    def _load_persisted_risk(self) -> None:
        try:
            if not os.path.isfile(RISK_CONFIG_PATH):
                self._partition_usd = float(LOCKED_PARTITION_USD)
                self._risk_locked = True
                self._apply_partition_guards(persist=False)
                self._persist_risk_config()
                return
            with open(RISK_CONFIG_PATH, encoding="utf-8") as fh:
                raw = json.load(fh)
            if float(raw.get("partition_usd") or 0) > 0:
                self._partition_usd = float(raw["partition_usd"])
            if raw.get("short_pct") is not None:
                self._short_pct = float(raw["short_pct"])
            if raw.get("long1_pct") is not None:
                self._long1_pct = float(raw["long1_pct"])
            if raw.get("long2_pct") is not None:
                self._long2_pct = float(raw["long2_pct"])
            self._risk_locked = True  # always locked to Sep23-25 desk
            if "exec_halted" in raw:
                self._user_exec_halted = bool(raw.get("exec_halted"))
            # Migrate out-of-policy locked sizing + force $100 partition.
            changed = self._apply_partition_guards(persist=False)
            usd_fixed = self._force_locked_partition_usd(persist=False)
            if changed or usd_fixed or float(raw.get("partition_usd") or 0) != LOCKED_PARTITION_USD:
                self._persist_risk_config()
            log.info(
                "scanner risk loaded partition=$%s short=%s%% l1=%s%% l2=%s%% locked=%s exec_halted=%s",
                self._partition_usd,
                self._short_pct,
                self._long1_pct,
                self._long2_pct,
                self._risk_locked,
                self._user_exec_halted,
            )
        except Exception as e:
            log.warning("load risk config: %s", e)
            self._partition_usd = float(LOCKED_PARTITION_USD)
            self._risk_locked = True
            self._apply_partition_guards(persist=False)

    def set_risk_config(
        self,
        partition_usd: float | None = None,
        short_pct: float | None = None,
        long1_pct: float | None = None,
        long2_pct: float | None = None,
    ) -> dict[str, Any]:
        # Hard lock: USD partition is always $100 (Sep 23–25). Mode switch / UI cannot change it.
        requested_usd = float(partition_usd) if partition_usd is not None else None
        if requested_usd is not None and abs(requested_usd - LOCKED_PARTITION_USD) > 1e-9:
            log.warning(
                "rejecting partition_usd=$%s — locked at $%s (Sep23-25)",
                requested_usd,
                LOCKED_PARTITION_USD,
            )

        if self._risk_locked:
            # Still migrate if locked out-of-policy config somehow remains.
            if is_toxic_legacy_sizing(self._short_pct, self._long1_pct, self._long2_pct):
                self._apply_partition_guards(persist=True)
                self._force_locked_partition_usd(persist=True)
            else:
                pct_changed = (
                    (short_pct is not None and float(short_pct) != self._short_pct)
                    or (long1_pct is not None and float(long1_pct) != self._long1_pct)
                    or (long2_pct is not None and float(long2_pct) != self._long2_pct)
                )
                self._force_locked_partition_usd(persist=True)
                # Locked desk: never allow leg-split drift; USD is always forced to $100.
                if pct_changed:
                    return {
                        "ok": False,
                        "error": "partition_locked",
                        "partition_usd": self._partition_usd,
                        "short_pct": self._short_pct,
                        "long1_pct": self._long1_pct,
                        "long2_pct": self._long2_pct,
                        "locked": True,
                        "partition_usd_locked": True,
                    }
                return {
                    "ok": True,
                    "partition_usd": self._partition_usd,
                    "short_pct": self._short_pct,
                    "long1_pct": self._long1_pct,
                    "long2_pct": self._long2_pct,
                    "locked": True,
                    "partition_usd_locked": True,
                }
        # Unlocked path still cannot leave $100.
        self._partition_usd = float(LOCKED_PARTITION_USD)
        if short_pct is not None:
            self._short_pct = max(1.0, min(100.0, float(short_pct)))
        if long1_pct is not None:
            self._long1_pct = max(1.0, min(100.0, float(long1_pct)))
        if long2_pct is not None:
            self._long2_pct = max(1.0, min(100.0, float(long2_pct)))
        self._apply_partition_guards(persist=False)
        self._risk_locked = True
        self._persist_risk_config()
        log.info(
            "scanner risk partition=$%s short=%s%% long1=%s%% long2=%s%% locked=%s",
            self._partition_usd,
            self._short_pct,
            self._long1_pct,
            self._long2_pct,
            self._risk_locked,
        )
        return {
            "ok": True,
            "locked": self._risk_locked,
            "partition_usd_locked": True,
            "partition_usd": self._partition_usd,
            "short_pct": self._short_pct,
            "long1_pct": self._long1_pct,
            "long2_pct": self._long2_pct,
        }

    def close_strategy(self, symbol: str) -> dict[str, Any]:
        """Close full pair — short + all hedge longs on symbol."""
        sym = symbol.upper()
        coin = self._coins.get(sym)
        if not coin:
            return {"ok": False, "error": "unknown_symbol"}
        coin.independent_legs_mode = False
        if coin.short or coin.long1 or coin.long2:
            return self._close_all(coin, "MANUAL_PAIR", force=True)
        if coin.status == STATUS_PENDING:
            coin.status = STATUS_WATCHING
            return {"ok": True, "cancelled_pending": sym}
        return {"ok": False, "error": "nothing_to_close"}

    def close_leg_manual(
        self,
        symbol: str,
        position_side: str,
        volume: float | None = None,
    ) -> dict[str, Any]:
        """Close one hedge leg. Closing SHORT always flattens the full pair (no orphan longs)."""
        sym = symbol.upper()
        ps = position_side.upper()
        if ps not in ("SHORT", "LONG"):
            return {"ok": False, "error": "invalid_position_side"}
        coin = self._coins.get(sym)
        if ps == "SHORT" and coin and (coin.short or coin.long1 or coin.long2):
            coin.independent_legs_mode = False
            return self._close_all(coin, "MANUAL_SHORT_FLATTEN", force=True)
        self._clear_close_backoff(sym)
        pair_gate.begin_close(sym)
        t0 = time.perf_counter()
        try:
            if not hasattr(self._connector, "close_by_position_side"):
                return {"ok": False, "error": "close_by_position_side_unsupported"}
            r = self._connector.close_by_position_side(sym, ps, volume)
            if not r.get("ok"):
                self._record_exit_outcome(
                    symbol=sym,
                    reason=f"MANUAL_{ps}",
                    ok=False,
                    status="rejected",
                    detail=str(r.get("error") or "close_failed"),
                    remaining=r.get("remaining_qty") or r.get("remaining"),
                )
                return r
            if coin and ps == "LONG":
                # Clear scanner longs only when exchange LONG is actually flat.
                still_long = False
                if not getattr(self._connector.cfg, "paper", False):
                    try:
                        still_long = bool(self._exchange_has_long(sym))
                        # Prefer force residual when available.
                        qty_fn = getattr(self._connector, "exchange_long_qty", None)
                        if callable(qty_fn):
                            still_long = float(qty_fn(sym) or 0) > 1e-12
                        left = self._connector.positions(sym, force=True, bypass_rest_cool=True)
                        still_long = any(
                            float(p.get("volume") or 0) > 1e-12
                            and (
                                str(p.get("positionSide") or "").upper() == "LONG"
                                or str(p.get("type") or "").upper() == "BUY"
                            )
                            for p in (left or [])
                        )
                    except Exception as e:
                        self._record_exit_outcome(
                            symbol=sym,
                            reason="MANUAL_LONG",
                            ok=False,
                            status="deferred",
                            detail=str(e),
                        )
                        return {
                            "ok": False,
                            "error": "long_close_verify_unavailable",
                            "detail": str(e),
                            "broker": "binance",
                        }
                if still_long:
                    self._record_exit_outcome(
                        symbol=sym,
                        reason="MANUAL_LONG",
                        ok=False,
                        status="pending",
                        detail="long_residual_after_close",
                    )
                    return {
                        "ok": False,
                        "error": "partial_close_remaining_legs",
                        "remaining_side": "LONG",
                        "broker": "binance",
                    }
                coin.independent_legs_mode = False
                coin.long1 = None
                coin.long2 = None
                coin.long1_peak_price = None
                coin.long2_peak_price = None
                coin.long1_was_closed = True
                coin.long2_was_closed = True
                coin.status = STATUS_SHORT if coin.short else STATUS_WATCHING
                self._refresh_exchange_tps(coin)
            self._connector.invalidate_positions_cache()
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            r["latency_ms"] = latency_ms
            r["position_side"] = ps
            r["closed"] = r.get("closed") or [r]
            pair_gate.record_order(
                symbol=sym,
                side=f"CLOSE_{ps}",
                order_id=r.get("order"),
                latency_ms=latency_ms,
                source="manual_leg",
            )
            self._record_exit_outcome(symbol=sym, reason=f"MANUAL_{ps}", ok=True, status="executed")
            log.info("manual close leg %s %s latency_ms=%s", sym, ps, latency_ms)
            return r
        finally:
            pair_gate.end_close(sym)

    def reset_symbol_if_flat(self, symbol: str) -> None:
        """Clear scanner legs when exchange position is gone."""
        from binance_connector import PositionsUnavailable

        sym = symbol.upper()
        try:
            open_syms = {str(p.get("symbol") or "").upper() for p in self._exchange_positions()}
        except PositionsUnavailable as e:
            log.warning("reset_symbol_if_flat %s deferred — positions unavailable: %s", sym, e)
            return
        if sym in open_syms:
            return
        coin = self._coins.get(sym)
        if not coin:
            return
        if coin.short or coin.long1 or coin.long2 or coin.status in (
            STATUS_SHORT,
            STATUS_LONG1,
            STATUS_LONG2,
            STATUS_PENDING,
        ):
            self._reset_coin_state(coin)

    def _ensure_pair_coherence(self, coin: CoinStrategy) -> bool:
        """
        Active pair = open primary short on exchange. Long 1 / Long 2 are recovery hedges
        that only live while the short lives. If the short is gone, flatten the full
        symbol — never leave orphan longs.
        """
        sym = coin.symbol
        if getattr(self._connector.cfg, "paper", False):
            if not coin.short and (coin.long1 or coin.long2):
                self._close_all(coin, "PAIR_NO_SHORT")
                return False
            return coin.short is not None or coin.long1 is not None or coin.long2 is not None

        try:
            has_short = self._exchange_has_short(sym)
            has_long = self._exchange_has_long(sym)
        except Exception as e:
            # 429/cool/unavailable → keep scanner state; never false SHORT_GONE / orphan flatten.
            from binance_connector import PositionsUnavailable

            if isinstance(e, PositionsUnavailable) or "positions unconfirmed" in str(e).lower() or "REST cooling" in str(e):
                log.warning("scanner %s coherence deferred — positions unavailable: %s", sym, e)
                return bool(coin.short or coin.long1 or coin.long2)
            raise

        # Live short the scanner lost track of (restart / missed ACK) — adopt and keep managing.
        if has_short and not coin.short:
            shorts, longs = self._adopt_symbol_from_exchange(coin)
            if shorts or longs:
                log.info("scanner %s adopted exchange pair during coherence check", sym)
            try:
                has_long = self._exchange_has_long(sym)
            except Exception as e:
                from binance_connector import PositionsUnavailable

                if isinstance(e, PositionsUnavailable) or "REST cooling" in str(e):
                    log.warning("scanner %s coherence deferred after adopt — %s", sym, e)
                    return True
                raise

        if coin.short and not has_short:
            # Naked 10x lock: an empty read is not proof the short is gone.
            # Oct 21 DOOD: failed 5x reduce → empty book → SHORT_GONE cleared state → reopen at 10x.
            fail_cache = getattr(self._connector, "_leverage_fail_cache", None) or {}
            blocked_at = float(fail_cache.get((sym, "reduce_blocked")) or 0.0)
            if blocked_at > 0 and (time.time() - blocked_at) < 300.0:
                log.warning("scanner %s SHORT_GONE deferred — naked 10x reduce still blocked", sym)
                return True
            # Permanent lock: sticky-empty / weight-pause is NOT proof the short is gone.
            # Oct20 PHA/AIN: fill OK → empty last_good → false SHORT_GONE → close storm.
            still_short, confirmed = self._force_confirm_short_open(sym)
            if not confirmed:
                log.warning("scanner %s SHORT_GONE deferred — force confirm unavailable", sym)
                return True
            if still_short:
                log.warning("scanner %s SHORT_GONE deferred — bypass confirm still shows short", sym)
                return True
            # A resting exchange stop/TP closed it: keep the rule's reason so the 24 h coin block
            # (INVALIDATION) and the ledger attribution stay correct.
            gone_reason = "SHORT_GONE_EXCHANGE"
            try:
                if self._short_adverse_pct(coin) >= PAIR_INVALIDATION_PCT - 0.25:
                    gone_reason = "INVALIDATION_EXCHANGE"
                elif coin.short.tp_price and coin.price and coin.price <= float(coin.short.tp_price) * 1.0025:
                    gone_reason = "SHORT_TP_EXCHANGE"
            except Exception:  # noqa: BLE001
                pass
            log.info("scanner %s short closed on exchange (%s) — flattening full pair", sym, gone_reason)
            self._close_all(coin, gone_reason, force=True)
            return False

        # Never leave orphan longs without the primary short — even in independent_legs_mode.
        if not has_short and (coin.long1 or coin.long2 or has_long):
            # Same unavailable/empty caution — do not orphan-chase on uncertain book.
            try:
                cool_left = float(getattr(self._connector, "rest_cooling_left", lambda: 0.0)() or 0.0)
            except Exception:
                cool_left = 0.0
            weight_left = 0.0
            try:
                pause = getattr(self._connector, "_weight_pause_left", None)
                weight_left = float(pause() or 0.0) if callable(pause) else 0.0
            except Exception:
                weight_left = 0.0
            if cool_left > 0.05 or weight_left > 0.05:
                log.warning(
                    "scanner %s ORPHAN_RECOVERY deferred — cool/weight pause",
                    sym,
                )
                return bool(coin.short or coin.long1 or coin.long2 or has_long)
            # Force-confirm short absence before orphan chase.
            still_short, confirmed = self._force_confirm_short_open(sym)
            if not confirmed:
                log.warning("scanner %s ORPHAN_RECOVERY deferred — confirm unavailable", sym)
                return bool(coin.short or coin.long1 or coin.long2 or has_long)
            if still_short:
                return True
            log.warning("scanner %s recovery/orphan long without short — flattening full pair", sym)
            self._close_all(coin, "ORPHAN_RECOVERY", force=True)
            return False

        # Phantom Long 1 / Long 2 in memory after the shared LONG side was flattened.
        if has_short and not has_long and (coin.long1 or coin.long2):
            if coin.long1:
                log.info("scanner %s clearing phantom Long 1 — exchange LONG flat", sym)
                coin.long1 = None
                coin.long1_peak_price = None
                coin.long1_was_closed = True
                if not coin.last_long1_exit_reason:
                    coin.last_long1_exit_reason = "EXCHANGE_FLAT"
            if coin.long2:
                log.info("scanner %s clearing phantom Long 2 — exchange LONG flat", sym)
                coin.long2 = None
                coin.long2_peak_price = None
                coin.long2_was_closed = True
                if not coin.last_long2_exit_reason:
                    coin.last_long2_exit_reason = "EXCHANGE_FLAT"
            coin.status = STATUS_SHORT if coin.short else STATUS_WATCHING

        # Repair: accidental sibling wipe left a naked short still past recovery gates.
        self._repair_naked_short_hedges(coin)

        if not coin.short and not coin.long1 and not coin.long2:
            return False

        return True

    def _repair_naked_short_hedges(self, coin: CoinStrategy) -> None:
        """Re-arm recovery longs wiped with the sibling on the shared LONG side.

        Intentional LONG1_TP / LONG1_PULLBACK / LONG2_* exits keep was_closed=True.
        SIBLING_WIPE clears was_closed so the surviving hedge can re-open while the
        short is still underwater past its gate.
        """
        if not coin.short or getattr(self._connector.cfg, "paper", False):
            return
        from binance_connector import PositionsUnavailable

        try:
            if self._exchange_has_long(coin.symbol):
                return
        except PositionsUnavailable:
            return
        adverse = self._short_adverse_pct(coin)
        repaired = False
        if (
            coin.long1 is None
            and coin.long1_was_closed
            and coin.last_long1_exit_reason == "SIBLING_WIPE"
            and adverse >= LONG1_ADVERSE_PCT
        ):
            coin.long1_was_closed = False
            coin.last_long1_exit_reason = ""
            repaired = True
        if (
            coin.long2 is None
            and coin.long2_was_closed
            and coin.last_long2_exit_reason == "SIBLING_WIPE"
            and adverse >= LONG2_ADVERSE_PCT
        ):
            coin.long2_was_closed = False
            coin.last_long2_exit_reason = ""
            repaired = True
        if repaired:
            log.info(
                "scanner %s hedge repair armed long1_closed=%s long2_closed=%s adverse=%.2f",
                coin.symbol,
                coin.long1_was_closed,
                coin.long2_was_closed,
                adverse,
            )

    def validate_open_pair_logic(self, symbol: str | None = None) -> list[dict[str, Any]]:
        """Audit open exchange positions against short-first rules."""
        from binance_connector import PositionsUnavailable

        issues: list[dict[str, Any]] = []
        with self._lock:
            try:
                positions = self._exchange_positions()
            except PositionsUnavailable as e:
                return [{"issue": "positions_unavailable", "severity": "warn", "detail": str(e)}]
            by_sym: dict[str, list[dict[str, Any]]] = {}
            for p in positions:
                sym = str(p.get("symbol") or "").upper()
                if not sym or float(p.get("volume") or 0) <= 1e-12:
                    continue
                if symbol and sym != symbol.upper():
                    continue
                by_sym.setdefault(sym, []).append(p)
            for sym, legs in by_sym.items():
                has_short = any(str(p.get("positionSide") or "").upper() == "SHORT" for p in legs)
                has_long = any(str(p.get("positionSide") or "").upper() == "LONG" for p in legs)
                coin = self._coins.get(sym)
                if has_long and not has_short:
                    issues.append({"symbol": sym, "issue": "orphan_long", "severity": "error"})
                if has_short and coin and coin.short is None:
                    issues.append({"symbol": sym, "issue": "short_not_adopted", "severity": "warn"})
                if has_short and coin and coin.short:
                    adverse = self._short_adverse_pct(coin)
                    if (
                        adverse >= LONG2_ADVERSE_PCT
                        and not has_long
                        and coin.long2 is None
                        and coin.long2_was_closed
                        and coin.last_long2_exit_reason == "SIBLING_WIPE"
                    ):
                        issues.append(
                            {
                                "symbol": sym,
                                "issue": "missing_long2_after_wipe",
                                "severity": "error",
                                "adverse_pct": round(adverse, 3),
                            }
                        )
                    elif adverse >= LONG1_ADVERSE_PCT and not has_long and coin.long1 is None and not coin.long1_was_closed:
                        issues.append(
                            {
                                "symbol": sym,
                                "issue": "long1_should_arm",
                                "severity": "info",
                                "adverse_pct": round(adverse, 3),
                            }
                        )
                    issues.append(
                        {
                            "symbol": sym,
                            "issue": "pair_state",
                            "severity": "ok",
                            "adverse_pct": round(adverse, 3),
                            "has_long": has_long,
                            "status": coin.status,
                            "long1_closed": coin.long1_was_closed,
                            "long2_closed": coin.long2_was_closed,
                            "scanner_long1": coin.long1 is not None,
                            "scanner_long2": coin.long2 is not None,
                        }
                    )
        return issues

    def _ensure_short_tp_orders(self, open_syms: set[str]) -> None:
        """Put back a missing resting TP on a live short (adopted after restart, or the
        entry-time TP was skipped). Same price the scanner already manages — no strategy change."""
        blocked, _ = _exec_env_blocked()
        place = getattr(self._connector, "place_tp_market", None)
        list_orders = getattr(self._connector, "open_orders", None)
        cfg = getattr(self._connector, "cfg", None)
        if blocked or not callable(place) or not callable(list_orders) or getattr(cfg, "paper", False):
            return
        seen = self.__dict__.setdefault("_tp_restore", {})
        now = time.time()
        for sym in list(seen):
            if sym not in open_syms:
                seen.pop(sym, None)
        for sym in sorted(open_syms):
            coin = self._coins.get(sym)
            short = coin.short if coin else None
            if not short or not short.tp_price or short.qty <= 0:
                continue
            state = seen.get(sym) or {}
            # Re-verify even after success: a failed close cancels resting orders first and
            # can leave the leg open with no TP (SKYAI Dec 14).
            if now - float(state.get("ts") or 0) < TP_RESTORE_RETRY_S:
                continue
            seen[sym] = {"ts": now, "ok": False}
            if coin.price and coin.price <= short.tp_price:
                continue  # already through TP — the scanner's own exit handles it
            try:
                rows = list_orders(sym) or []
            except Exception as e:  # noqa: BLE001
                log.info("TP_RESTORE_DEFER coin=%s err=%s", sym, e)
                continue
            place_sl = getattr(self._connector, "place_sl_market", None)
            if EXCHANGE_STOP_ENABLED and callable(place_sl) and short.entry and not any(
                str(o.get("type") or "").upper() in ("STOP_MARKET", "STOP") and str(o.get("side") or "").upper() == "BUY"
                for o in rows
            ):
                sl_px = float(short.entry) * (1.0 + PAIR_INVALIDATION_PCT / 100.0)
                if not coin.price or coin.price < sl_px:
                    rs = place_sl(sym, "SELL", sl_px, float(short.qty), client_id=f"slr_{sym}_{int(now)}"[:36])
                    if rs.get("ok"):
                        log.info("SL_RESTORE_OK coin=%s sl=%s qty=%s order=%s", sym, sl_px, short.qty, rs.get("order_id"))
                    else:
                        log.warning("SL_RESTORE_FAIL coin=%s sl=%s err=%s", sym, sl_px, rs.get("error"))
            if any(
                "TAKE_PROFIT" in str(o.get("type") or "").upper() and str(o.get("side") or "").upper() == "BUY"
                for o in rows
            ):
                seen[sym]["ok"] = True
                continue
            r = place(sym, "SELL", float(short.tp_price), float(short.qty), client_id=f"tpr_{sym}_{int(now)}"[:36])
            if r.get("ok"):
                seen[sym]["ok"] = True
                log.info("TP_RESTORE_OK coin=%s tp=%s qty=%s order=%s", sym, short.tp_price, short.qty, r.get("order_id"))
            else:
                log.warning("TP_RESTORE_FAIL coin=%s tp=%s err=%s", sym, short.tp_price, r.get("error"))

    def reconcile_from_exchange(self) -> dict[str, Any]:
        """Sync scanner state to Binance — flatten orphan longs, adopt live shorts, reset flat symbols."""
        with self._lock:
            return self._reconcile_from_exchange_locked()

    def _reconcile_from_exchange_locked(self) -> dict[str, Any]:
        # Orphan / flat decisions require a *confirmed* book. Sticky or 429-empty must not
        # invent orphans or wipe live scanner state (live US/RLC incidents).
        from binance_connector import PositionsUnavailable

        # A late fill only shows up on a live read, so pull those symbols past the sticky book.
        for sym in self._engine.unknown_symbols():
            self._fresh_leg_volumes(sym)
        try:
            # Prefer shared/confirmed book. Full-book force every 30s was the testnet
            # HARD→418 stampede (one call ≈ 1.7k–2.8k used-weight). Connector gates
            # full-book; confirmed_positions reuses last_good inside the share window.
            conf = getattr(self._connector, "confirmed_positions", None)
            if callable(conf):
                positions = conf(max_age_s=30.0)
            else:
                positions = self._connector.positions(force=True)
        except PositionsUnavailable as e:
            log.warning("reconcile deferred — positions unavailable: %s", e)
            if "cooling" not in str(e).lower():
                self._engine.breaker.record_failure("book", str(e))
            return {"ok": False, "deferred": True, "error": "positions_unavailable", "detail": str(e)}
        except Exception as e:
            log.warning("reconcile deferred — positions fetch failed: %s", e)
            self._engine.breaker.record_failure("book", str(e))
            return {"ok": False, "deferred": True, "error": "positions_fetch_failed", "detail": str(e)}
        self._engine.breaker.record_success("book")

        open_syms = {
            str(p.get("symbol") or "").upper()
            for p in positions
            if str(p.get("symbol") or "") and float(p.get("volume") or 0) > 1e-12
        }
        reset: list[str] = []
        # Exchange-first: any long without a short is illegal under short-first rules.
        for sym in sorted(open_syms):
            try:
                has_long = self._exchange_has_long(sym)
                has_short = self._exchange_has_short(sym)
            except PositionsUnavailable as e:
                log.warning("reconcile %s skip orphan check — positions unavailable: %s", sym, e)
                continue
            if has_long and not has_short:
                log.warning("reconcile %s flatten orphan long without short", sym)
                try:
                    r = self._connector.close_position(sym, None)
                except Exception as e:
                    log.warning("reconcile flatten %s: %s", sym, e)
                    continue
                if not r.get("ok"):
                    log.warning("reconcile %s flatten incomplete — keep blocking entries", sym)
                    continue
                coin = self._coins.get(sym)
                if coin:
                    self._reset_coin_state(coin)
                reset.append(sym)
                open_syms.discard(sym)
        # Adopt live shorts the scanner forgot (restart) BEFORE resetting flat coins,
        # otherwise an open SHORT stays on status Scanning and is never managed.
        adopted = self.adopt_open_strategies_from_exchange()
        if adopted.get("symbols"):
            log.info(
                "reconcile adopted exchange strategies shorts=%s longs=%s symbols=%s",
                adopted.get("adopted_shorts"),
                adopted.get("adopted_longs"),
                adopted.get("symbols"),
            )
        for coin in list(self._coins.values()):
            sym = coin.symbol
            if sym in open_syms:
                try:
                    short_live = self._exchange_has_short(sym)
                except PositionsUnavailable as e:
                    log.warning("reconcile %s skip recovery check — positions unavailable: %s", sym, e)
                    continue
                if not short_live and (coin.long1 or coin.long2):
                    log.warning("reconcile %s flatten scanner recovery without short", sym)
                    try:
                        self._connector.close_position(sym, None)
                    except Exception as e:
                        log.warning("reconcile flatten %s: %s", sym, e)
                    self._reset_coin_state(coin)
                    reset.append(sym)
                continue
            # Confirmed absent from exchange book — safe to clear scanner state.
            if coin.short or coin.long1 or coin.long2 or coin.status in (
                STATUS_SHORT,
                STATUS_LONG1,
                STATUS_LONG2,
                STATUS_PENDING,
            ):
                self._reset_coin_state(coin)
                reset.append(coin.symbol)
        self._align_leg_quantities(positions)
        self._ensure_short_tp_orders(open_syms)
        if not self._recovery_complete and getattr(self._connector, "_connected", False):
            self._recovery_complete = True
            log.info("RECOVERY_COMPLETE open_symbols=%s adopted=%s", sorted(open_syms), adopted.get("symbols"))
        if reset:
            self._maybe_execute_best_pending()
        return {
            "ok": True,
            "open_symbols": sorted(open_syms),
            "reset_symbols": reset,
            "adopted": adopted,
        }

    def _align_leg_quantities(self, positions: list[dict[str, Any]]) -> None:
        """Report any size gap. Book a late fill, the one gap that only a fault can cause.

        A smaller exchange size is logged and left alone. Rewriting it changes what RESCUE sees
        after a resting TP fires, which is a trading decision. Tolerance sits above rounding.
        """
        book_ms = int(float(getattr(self._connector, "_last_good_positions_ts", 0.0) or 0.0) * 1000)
        for coin in self._coins.values():
            if not (coin.short or coin.long1 or coin.long2):
                continue
            # A book read before the latest order cannot judge that order.
            latest = max(coin.entry_submit_ms, coin.long1_submit_ms, coin.long2_submit_ms)
            if book_ms <= latest + 1000:
                continue
            rows = [p for p in positions if str(p.get("symbol") or "").upper() == coin.symbol]
            live_short = sum(float(p.get("volume") or 0) for p in rows if p.get("positionSide") == "SHORT")
            live_long = sum(float(p.get("volume") or 0) for p in rows if p.get("positionSide") == "LONG")
            if coin.short and live_short > 0 and abs(coin.short.qty - live_short) > 0.005 * live_short:
                self._log_qty_gap(coin.symbol, "SHORT", coin.short.qty, live_short)
                if live_short > coin.short.qty:
                    coin.short.qty = live_short
            legs = [leg for leg in (coin.long1, coin.long2) if leg]
            held = sum(leg.qty for leg in legs)
            if legs and live_long > 0 and abs(held - live_long) > 0.005 * live_long:
                self._log_qty_gap(coin.symbol, "LONG", held, live_long)
                if live_long > held:
                    for leg in legs:
                        leg.qty = leg.qty * live_long / held

    def _log_qty_gap(self, symbol: str, side: str, scanner_qty: float, exchange_qty: float) -> None:
        key = (symbol, side, round(exchange_qty, 8))
        if key != self._last_qty_gap.get((symbol, side)):
            self._last_qty_gap[(symbol, side)] = key
            log.warning("RECONCILE_QTY %s %s scanner=%s exchange=%s", symbol, side, scanner_qty, exchange_qty)

    def _reset_coin_state(self, coin: CoinStrategy) -> None:
        for which in ("entry", "long1", "long2"):
            self._resend_after_ttl.discard((coin.symbol, which))
        coin.short = None
        coin.long1 = None
        coin.long2 = None
        coin.long1_was_closed = False
        coin.long2_was_closed = False
        coin.short_was_closed = False
        coin.long1_peak_price = None
        coin.long2_peak_price = None
        coin.short_trough_price = None
        coin.long1_opened_ms = 0
        coin.long2_opened_ms = 0
        coin.short_opened_ms = 0
        coin.short_adverse_peak_pct = 0.0
        coin.independent_legs_mode = False
        coin.status = STATUS_CLOSED
        coin.highest_price = None
        coin.qualifying_pct = 0.0
        coin.entry_signal_key = ""
        coin.submitted_entry_signal_id = ""
        coin.submitted_long1_signal_id = ""
        coin.submitted_long2_signal_id = ""
        coin.entry_submit_ms = 0
        coin.long1_submit_ms = 0
        coin.long2_submit_ms = 0
        coin.last_long1_exit_reason = ""
        coin.last_long2_exit_reason = ""
        coin.unrealized_pnl = 0.0
        coin.retrace_pct = 0.0
        self._in_flight.discard(coin.symbol)
        self._clear_close_backoff(coin.symbol)

    def _can_emit_tf_signal(self, tf: str) -> bool:
        window = SIGNAL_WINDOW_SEC.get(tf, 180)
        now = time.time()
        q = self._tf_emit_times.setdefault(tf, deque(maxlen=SIGNALS_PER_TF + 2))
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= SIGNALS_PER_TF:
            return False
        q.append(now)
        return True

    def _emit_signal(self, coin: CoinStrategy, event: str) -> None:
        tf = coin.best_tf or "15m"
        if event == "watch" and not self._can_emit_tf_signal(tf):
            return
        # Always surface pending/entry events — do not throttle execution-critical signals.
        sig = {
            "id": f"{coin.symbol}-{event}-{int(time.time() * 1000)}",
            "symbol": coin.symbol,
            "coin": coin.symbol.replace("USDT", ""),
            "event": event,
            "timeframe": tf,
            "pctGain": round(coin.best_pct, 2),
            "retracePct": round(coin.retrace_pct, 2),
            "price": round(coin.price, 8),
            "status": coin.status,
            "ts": int(time.time() * 1000),
        }
        self._recent_signals.appendleft(sig)

    def trade_blocks(self) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        for coin in self._coins.values():
            if coin.status not in (STATUS_PENDING, STATUS_SHORT, STATUS_LONG1, STATUS_LONG2):
                continue
            legs = []
            if coin.short:
                legs.append({"leg": "Short", "side": "SELL", "entry": coin.short.entry, "qty": coin.short.qty})
            if coin.long1:
                legs.append({"leg": "Long 1", "side": "BUY", "entry": coin.long1.entry, "qty": coin.long1.qty})
            if coin.long2:
                legs.append(
                    {
                        "leg": "Long 2",
                        "side": coin.long2.side,
                        "entry": coin.long2.entry,
                        "qty": coin.long2.qty,
                    }
                )
            blocks.append(
                {
                    "symbol": coin.symbol,
                    "coin": coin.symbol.replace("USDT", ""),
                    "status": coin.status,
                    "price": round(coin.price, 8),
                    "pctGain": round(coin.best_pct, 2),
                    "retracePct": round(coin.retrace_pct, 2),
                    "timeframe": coin.best_tf,
                    "unrealizedPnl": round(coin.unrealized_pnl, 2),
                    "legs": legs,
                    "canClose": True,
                }
            )
        blocks.sort(
            key=lambda b: (
                0 if b["status"] in (STATUS_SHORT, STATUS_LONG1, STATUS_LONG2) else 1,
                -b["pctGain"],
            )
        )
        return blocks

    def full_snapshot(self) -> dict[str, Any]:
        return {
            "rows": self.snapshot_rows(),
            "scanner": self.status(),
            "signals": list(self._recent_signals),
            "blocks": self.trade_blocks(),
            "execution_events": self._engine.events()[:16],
            "position_logic": self.validate_open_pair_logic(),
            "ts": int(time.time() * 1000),
        }

    @staticmethod
    def _utc_day_key() -> str:
        import datetime as _dt

        return _dt.datetime.utcnow().strftime("%Y-%m-%d")

    def _bump_trades_closed(self) -> None:
        day = self._utc_day_key()
        if day != self._trades_day_key:
            self._trades_day_key = day
            self._trades_closed_today = 0
        self._trades_closed_today += 1

    def _global_active_symbol(self) -> str | None:
        """Symbol with open scanner legs OR any live exchange position (blocks stacking).

        Fail closed on unconfirmed book: keep last known active so we never open a
        second pair while exposure may still be live (Sep–Oct stacking class).
        """
        from binance_connector import PositionsUnavailable

        for coin in self._coins.values():
            if coin.short or coin.long1 or coin.long2:
                self._last_known_active_symbol = coin.symbol
                return coin.symbol
            if coin.status in (STATUS_SHORT, STATUS_LONG1, STATUS_LONG2):
                self._last_known_active_symbol = coin.symbol
                return coin.symbol
        try:
            rows = self._exchange_positions()
        except PositionsUnavailable:
            return self._last_known_active_symbol
        for p in rows:
            sym = str(p.get("symbol") or "").upper()
            vol = float(p.get("volume") or 0)
            if sym and vol > 1e-12:
                self._last_known_active_symbol = sym
                return sym
        self._last_known_active_symbol = None
        return None

    def _record_exit_outcome(
        self,
        *,
        symbol: str,
        reason: str,
        ok: bool,
        status: str,
        detail: str = "",
        remaining: Any = None,
    ) -> None:
        """Immutable exit audit ring — never silently discard failed/deferred closes."""
        row = {
            "ts_ms": int(time.time() * 1000),
            "symbol": str(symbol or "").upper(),
            "reason": str(reason or ""),
            "ok": bool(ok),
            "status": str(status or ""),
            "detail": str(detail or "")[:240],
            "remaining": remaining,
        }
        self._exit_outcomes.append(row)
        if not ok:
            log.warning(
                "EXIT_OUTCOME status=%s symbol=%s reason=%s detail=%s remaining=%s",
                status,
                row["symbol"],
                reason,
                row["detail"],
                remaining,
            )
        else:
            log.info(
                "EXIT_OUTCOME status=%s symbol=%s reason=%s",
                status,
                row["symbol"],
                reason,
            )

    def recent_exit_outcomes(self, limit: int = 32) -> list[dict[str, Any]]:
        n = max(1, min(128, int(limit)))
        return list(self._exit_outcomes)[-n:]

    def _has_open_strategy(self) -> bool:
        return self._global_active_symbol() is not None

    def _entry_score(self, coin: CoinStrategy) -> float:
        """Rank pending candidates — momentum + retrace, prefer liquid names."""
        import math

        tf_bonus = {"15m": 1.5, "5m": 1.0, "3m": 0.75, "1m": 0.5}.get(coin.best_tf, 0.0)
        vol = max(float(coin.quote_vol_24h or 0.0), 1.0)
        # Mild preference for size — never overrides a dead pump that fails signal gates.
        vol_bonus = min(4.0, max(0.0, math.log10(vol / 1_000_000.0)))
        return coin.best_pct * 10.0 + coin.retrace_pct * 2.0 + tf_bonus + vol_bonus

    def _pending_candidates(self) -> list[CoinStrategy]:
        now_ms = int(time.time() * 1000)
        out: list[CoinStrategy] = []
        for coin in self._coins.values():
            if coin.symbol in self._in_flight:
                continue
            if coin.short:
                continue
            if coin.status != STATUS_PENDING:
                continue
            self._demote_stale_pending(coin)
            if coin.status != STATUS_PENDING:
                continue
            if not self._liquidity_ok(coin):
                continue
            if not self._retrace_entry_ok(coin):
                continue
            if self._in_entry_cooldown(coin.symbol):
                continue
            gain = max(coin.qualifying_pct or 0.0, self._entry_qualify_pct(coin))
            if gain < GAIN_THRESHOLD_PCT:
                continue
            if not self._live_entry_ok(coin) or not self._pump_still_alive(coin):
                continue
            stale_ms = PENDING_QUEUE_MS if self._has_open_strategy() else PENDING_STALE_MS
            if stale_ms > 0 and coin.last_update_ms and now_ms - coin.last_update_ms > stale_ms:
                coin.status = STATUS_WATCHING
                continue
            out.append(coin)
        out.sort(key=self._entry_score, reverse=True)
        return out

    def _maybe_execute_best_pending(self) -> None:
        """One open strategy at a time — best qualifier enters; rest stay queued until close."""
        ok, reason = self._order_session_ok()
        if not ok:
            if reason:
                self._last_exec_error = reason
            return
        if self._one_at_a_time and self._has_open_strategy():
            now_ms = int(time.time() * 1000)
            if now_ms - self._last_queue_block_log_ms >= 15000:
                self._last_queue_block_log_ms = now_ms
                pending = self._pending_candidates()
                if pending:
                    log.info(
                        "scanner queue waiting behind %s — best=%s pending=%s",
                        self._global_active_symbol(),
                        pending[0].symbol,
                        [c.symbol for c in pending[:5]],
                    )
            return
        candidates = self._pending_candidates()
        if not candidates:
            return
        # Try best first; fall through if blocked/failed without opening.
        if self._new_exposure_block():
            return
        from binance_connector import PositionsUnavailable

        for coin in candidates[:5]:
            before = bool(coin.short)
            self._try_open_short_entry(coin)
            try:
                if coin.short or (not before and self._exchange_has_short(coin.symbol)):
                    return
            except PositionsUnavailable:
                return
            if self._one_at_a_time and self._has_open_strategy():
                return

    def status(self) -> dict[str, Any]:
        from binance_connector import PositionsUnavailable

        try:
            active_sym = self._global_active_symbol()
        except PositionsUnavailable:
            active_sym = self._last_known_active_symbol
        try:
            pending = self._pending_candidates()
        except PositionsUnavailable:
            pending = []
        active = sum(1 for c in self._coins.values() if c.active() or c.short or c.long1 or c.long2)
        try:
            can_exec, block_reason = self._order_session_ok()
        except PositionsUnavailable:
            can_exec, block_reason = False, "positions_unavailable"
        env_blocked, _ = _exec_env_blocked()
        return {
            "last_tick_age_s": round(time.monotonic() - self._last_tick_mono, 1) if self._last_tick_mono else None,
            "recovery_complete": self._recovery_complete,
            "circuit": self._engine.breaker.state(),
            "enabled": self._enabled,
            "exec_enabled": can_exec,
            "can_execute": can_exec,
            "exec_block": block_reason or None,
            "user_exec_halted": self._user_exec_halted,
            "exec_env_controlled": env_blocked,
            "last_exec_error": self._last_exec_error,
            "one_trade_at_a_time": self._one_at_a_time,
            "daily_limit": None,
            "trades_closed_today": self._trades_closed_today,
            "active_symbol": active_sym,
            "pending_count": len(pending),
            "best_pending": pending[0].symbol if pending else None,
            "symbols_tracked": len(self._coins),
            "watchlist": sum(1 for c in self._coins.values() if c.active()),
            "active_strategies": active,
            "partition_usd": LOCKED_PARTITION_USD,
            "short_partition_pct": self._short_pct,
            "long1_partition_pct": self._long1_pct,
            "long2_partition_pct": self._long2_pct,
            "long_pullback_pct": LONG_HEDGE_PULLBACK_PCT,
            "short_pullback_pct": SHORT_TRAIL_PULLBACK_PCT,
            "short_tp_pct": SHORT_TP_PCT,
            "recovery_hedges_enabled": RECOVERY_HEDGES_ENABLED,
            "scanner_variant": SCANNER_VARIANT or "sep_retrace07",
            "min_pct_24h": MIN_PCT_24H,
            "max_pct_24h": MAX_PCT_24H,
            "long_tp_pct": LONG_TP_PCT,
            "min_live_entry_pct": MIN_LIVE_ENTRY_PCT,
            "max_retrace_entry_pct": MAX_RETRACE_ENTRY_PCT,
            "entry_timeframe": ENTRY_TIMEFRAME,
            "risk_locked": True,
            "partition_usd_locked": True,
            "last_exec_latency_ms": self._last_exec_latency_ms,
            "execution_events": self._engine.events()[:12],
            "strategy_id": "short_first_v1",
            "strategy_name": "Short → Long 1 → Long 2",
            "min_quote_vol_24h": MIN_QUOTE_VOL_24H,
            "volume_map_ready": self._volume_map_ready,
            "market_stats_age_s": self.market_stats_age_s(),
            "shadow_variants": self._shadow.summary() if self._shadow is not None else None,
            "invalidation_cooldown_s": INVALIDATION_COOLDOWN_MS // 1000,
            "retrace_entry_pct": RETRACE_ENTRY_PCT,
            "gain_threshold_pct": GAIN_THRESHOLD_PCT,
            "invalidation_pct": PAIR_INVALIDATION_PCT,
            "episode_cooldown_s": EPISODE_COOLDOWN_MS // 1000,
            "reconcile_interval_ms": RECONCILE_INTERVAL_MS,
            "reconcile_idle_ms": RECONCILE_IDLE_MS,
        }

    def load_symbols(self, symbols: list[str]) -> None:
        for s in symbols:
            sym = s.upper()
            if sym.endswith("USDT"):
                self._symbols_usdt.add(sym)
                if sym not in self._coins:
                    self._coins[sym] = CoinStrategy(symbol=sym)

    def on_tick(
        self,
        symbol: str,
        price: float,
        ts_ms: int | None = None,
        pct_24h: float | None = None,
        quote_vol_24h: float | None = None,
    ) -> None:
        if not self._enabled:
            return
        sym = symbol.upper()
        if sym not in self._symbols_usdt:
            return
        if price <= 0:
            return
        self._last_tick_mono = time.monotonic()
        with self._lock:
            self._on_tick_locked(sym, price, ts_ms, pct_24h, quote_vol_24h)

    def _on_tick_locked(
        self,
        sym: str,
        price: float,
        ts_ms: int | None = None,
        pct_24h: float | None = None,
        quote_vol_24h: float | None = None,
    ) -> None:
        now_ms = int(ts_ms or time.time() * 1000)
        # Periodic exchange sync — catches orphan shorts outside scanner state.
        # Skip while REST-cool: force reads are unavailable and were inventing orphans.
        # Idle flat books use a much slower interval — 12s force spam caused IP bans alone.
        if not getattr(self._connector.cfg, "paper", False):
            cool_left = 0.0
            try:
                cool_left = float(getattr(self._connector, "rest_cooling_left", lambda: 0.0)() or 0.0)
            except Exception:
                cool_left = 0.0
            weight_left = 0.0
            try:
                pause = getattr(self._connector, "_weight_pause_left", None)
                if callable(pause):
                    weight_left = float(pause() or 0.0)
                else:
                    until = float(getattr(self._connector, "_weight_cool_until", 0.0) or 0.0)
                    weight_left = max(0.0, until - time.monotonic())
            except Exception:
                weight_left = 0.0
            # Cheap timer test first: the O(symbols) flat walk ran on every tick of every
            # symbol, which held the scanner lock for most of each miniTicker frame.
            since_reconcile_ms = now_ms - self._last_reconcile_ms
            if (
                cool_left <= 0.25
                and weight_left <= 0.05
                and since_reconcile_ms >= max(3000, RECONCILE_INTERVAL_MS)
                and since_reconcile_ms
                >= max(
                    3000,
                    RECONCILE_IDLE_MS if self._is_flat_for_reconcile() else RECONCILE_INTERVAL_MS,
                )
            ):
                self._last_reconcile_ms = now_ms
                try:
                    self.reconcile_from_exchange()
                except Exception as e:
                    log.warning("reconcile_from_exchange: %s", e)
        coin = self._coins.get(sym)
        if not coin:
            coin = CoinStrategy(symbol=sym)
            self._coins[sym] = coin

        coin.price = price
        coin.last_update_ms = now_ms
        if pct_24h is not None:
            coin.pct_24h = pct_24h
        # Testnet stream volume runs 8-250x mainnet, so it would satisfy any liquidity floor.
        # On testnet the floor is fed only by apply_volume_map (mainnet 24h).
        if (
            quote_vol_24h is not None
            and quote_vol_24h >= 0
            and not getattr(self._connector.cfg, "testnet", False)
        ):
            coin.quote_vol_24h = quote_vol_24h
        if getattr(self._connector.cfg, "paper", False):
            try:
                from paper_simulator import paper_store

                spread = price * 0.0001
                paper_store.set_tick(sym, price - spread, price + spread)
            except Exception:
                pass
        coin._history.append(PricePoint(now_ms, price))
        if self._shadow is not None:
            try:
                self._shadow.on_price(sym, price, now_ms)
            except Exception as e:  # noqa: BLE001
                log.warning("shadow price %s: %s", sym, e)
        self._prune_history(coin, now_ms)
        coin.pct_1m, coin.pct_3m, coin.pct_5m, coin.pct_15m = self._rolling_pcts(coin, now_ms)
        coin.best_pct, coin.best_tf = self._best_move(coin)
        qualify_pct = self._entry_qualify_pct(coin)

        # Restart amnesia guard: an open exchange short with no scanner leg must be adopted
        # before the Watching/Pending machine runs, or the pair is never managed again.
        adopted_now = False
        if coin.short is None and not getattr(self._connector.cfg, "paper", False):
            retry_ok = now_ms - int(self._adopt_attempt_ms.get(sym) or 0) >= ADOPT_RETRY_MS
            if retry_ok and sym in self._cached_short_symbols():
                self._adopt_attempt_ms[sym] = now_ms
                try:
                    shorts, _longs = self._adopt_symbol_from_exchange(coin)
                    adopted_now = shorts > 0
                except Exception as e:
                    log.warning("scanner tick adopt %s: %s", sym, e)

        if adopted_now:
            self._manage_positions(coin)
        elif coin.status in (STATUS_SCANNING, STATUS_CLOSED):
            if qualify_pct >= GAIN_THRESHOLD_PCT:
                coin.status = STATUS_WATCHING
                coin.highest_price = price
                coin.retrace_pct = 0.0
                coin.qualifying_pct = max(coin.qualifying_pct or 0.0, qualify_pct)
                coin.best_tf = ENTRY_TIMEFRAME
                self._emit_signal(coin, "watch")
        elif coin.status in (STATUS_WATCHING, STATUS_PENDING):
            if qualify_pct >= GAIN_THRESHOLD_PCT:
                coin.qualifying_pct = max(coin.qualifying_pct or 0.0, qualify_pct)
                coin.best_tf = ENTRY_TIMEFRAME
            if coin.highest_price is None or price > coin.highest_price:
                coin.highest_price = price
            if coin.highest_price and coin.highest_price > 0:
                coin.retrace_pct = ((coin.highest_price - price) / coin.highest_price) * 100.0
            self._demote_stale_pending(coin)
            if coin.status == STATUS_PENDING and coin.retrace_pct < RETRACE_ENTRY_PCT:
                coin.status = STATUS_WATCHING
            elif (
                self._entry_signal_ok(coin)
                and coin.status != STATUS_PENDING
            ):
                coin.status = STATUS_PENDING
                coin.best_tf = ENTRY_TIMEFRAME
                if not coin.entry_signal_key:
                    peak = coin.highest_price or price
                    coin.entry_signal_key = f"{sym}_{int(peak * 10000)}_{int((coin.qualifying_pct or 0) * 100)}"
                self._emit_signal(coin, "pending")
                if self._shadow is not None:
                    try:
                        self._shadow.on_signal(sym, price, float(coin.pct_24h or 0.0), now_ms)
                    except Exception as e:  # noqa: BLE001
                        log.warning("shadow signal %s: %s", sym, e)
                # Ranked queue only — never fire first-to-pending from this tick.
            elif coin.status == STATUS_PENDING and self._entry_signal_ok(coin):
                pass  # wait for _maybe_execute_best_pending

        if not adopted_now and (coin.short or coin.long1 or coin.long2):
            self._manage_positions(coin)

        # Only a queued coin can fire, and it ticks every frame. Ranking still scans every
        # candidate, and _close_all re-runs the queue the moment the slot frees.
        if coin.status == STATUS_PENDING:
            if self._one_at_a_time and self._order_session_ok()[0] and not self._has_open_strategy():
                self._maybe_execute_best_pending()
            elif not self._one_at_a_time and self._order_session_ok()[0]:
                self._maybe_execute_best_pending()

        self._maybe_broadcast()

    def snapshot_rows(self) -> list[dict[str, Any]]:
        with self._lock:
            return self._snapshot_rows_locked()

    def _snapshot_rows_locked(self) -> list[dict[str, Any]]:
        rows = []
        for coin in self._coins.values():
            # Live market view: include any coin with recent price + meaningful move,
            # or an active strategy state — does not change entry/gain thresholds.
            hot_24h = abs(coin.pct_24h) >= 1.0
            hot_tf = max(
                abs(coin.pct_1m),
                abs(coin.pct_3m),
                abs(coin.pct_5m),
                abs(coin.pct_15m),
                abs(coin.best_pct),
            ) >= 0.5
            if not hot_tf and not hot_24h and not coin.active() and not coin.short:
                if coin.price <= 0:
                    continue
                # Still surface top-priced tracked names sparingly via absolute change
                if abs(coin.best_pct) < 0.35 and abs(coin.pct_24h) < 0.5:
                    continue
            rows.append(self._row(coin))
        rows.sort(
            key=lambda r: (
                {
                    STATUS_PENDING: 0,
                    STATUS_WATCHING: 1,
                    STATUS_SHORT: 2,
                    STATUS_LONG1: 3,
                    STATUS_LONG2: 4,
                }.get(r.get("status"), 5),
                -max(
                    abs(r.get("pctGain") or 0),
                    abs(r.get("pct1m") or 0),
                    abs(r.get("pct3m") or 0),
                    abs(r.get("pct5m") or 0),
                    abs(r.get("pct15m") or 0),
                    abs(r.get("pct24h") or 0) * 0.35,
                ),
            )
        )
        return rows[:MAX_WATCHLIST]

    def apply_volume_map(self, vol_map: dict[str, float]) -> int:
        n = 0
        for sym, vol in vol_map.items():
            coin = self._coins.get(sym.upper())
            if not coin:
                continue
            coin.quote_vol_24h = float(vol)
            n += 1
        if n > 0:
            self._volume_map_ready = True
        return n

    def apply_funding_rate_map(self, rate_map: dict[str, float]) -> int:
        n = 0
        for sym, rate in rate_map.items():
            coin = self._coins.get(sym.upper())
            if not coin:
                continue
            coin.funding_rate = rate
            n += 1
        return n

    def apply_24h_pct_map(self, pct_map: dict[str, float]) -> int:
        """Refresh 24h % from REST ticker (does not change gain/retrace entry rules)."""
        if not pct_map:
            return 0
        n = 0
        for sym, pct in pct_map.items():
            coin = self._coins.get(sym.upper())
            if not coin:
                continue
            try:
                coin.pct_24h = float(pct)
                n += 1
            except (TypeError, ValueError):
                continue
        if n:
            self._market_stats_at = time.time()
            self._last_broadcast = 0.0
            self._maybe_broadcast()
        return n

    def seed_history_from_klines(self, symbols: list[str] | None = None, limit_bars: int = 20) -> int:
        """
        Seed ~15–20 minutes of 1m closes so rolling 1m/3m/5m/15m tick % works immediately
        instead of waiting for live ticks to accumulate.
        """
        if not self._enabled:
            return 0
        syms = [s.upper() for s in (symbols or list(self._symbols_usdt)) if s]
        if not syms:
            return 0
        # Cap REST fan-out — prefer symbols already receiving ticks / high 24h move.
        scored: list[tuple[float, str]] = []
        for sym in syms:
            coin = self._coins.get(sym)
            score = abs(coin.pct_24h) if coin else 0.0
            if coin and coin.price > 0:
                score += 0.1
            scored.append((score, sym))
        scored.sort(reverse=True)
        # Hard cap — 60×klines on boot alone pushed used-weight past 5000 → 418.
        pick = [s for _, s in scored[: min(12, len(scored))]]
        seeded = 0
        for sym in pick:
            weight_left = 0.0
            try:
                pause = getattr(self._connector, "_weight_pause_left", None)
                if callable(pause):
                    weight_left = float(pause() or 0.0)
            except Exception:
                weight_left = 0.0
            used = 0.0
            try:
                used = float(getattr(self._connector, "used_weight_1m", lambda: 0.0)() or 0.0)
            except Exception:
                used = 0.0
            if weight_left > 0.05 or used >= 1700.0:
                log.warning(
                    "scanner history seed aborted after %s (weight_left=%.0f used=%.0f)",
                    seeded,
                    weight_left,
                    used,
                )
                break
            coin = self._coins.get(sym)
            if not coin:
                continue
            if len(coin._history) >= max(8, limit_bars // 2):
                continue
            try:
                bars = self._connector.bars_interval(sym, interval="1m", count=limit_bars)
            except Exception as e:
                log.debug("seed klines %s: %s", sym, e)
                continue
            time.sleep(0.12)
            if not bars:
                continue
            now_ms = int(time.time() * 1000)
            for bar in bars:
                ts = int(bar.get("t") or 0)
                close = float(bar.get("c") or 0)
                if ts <= 0 or close <= 0:
                    continue
                # kline open time → approximate close time (+1m)
                coin._history.append(PricePoint(ts + 60_000, close))
            self._prune_history(coin, now_ms)
            if coin.price <= 0 and bars:
                coin.price = float(bars[-1].get("c") or 0)
                coin.last_update_ms = now_ms
            coin.pct_1m, coin.pct_3m, coin.pct_5m, coin.pct_15m = self._rolling_pcts(coin, now_ms)
            coin.best_pct, coin.best_tf = self._best_move(coin)
            seeded += 1
        if seeded:
            log.info("scanner seeded 1m history for %s symbols", seeded)
            self._last_broadcast = 0.0
            self._maybe_broadcast()
        return seeded

    def _row(self, coin: CoinStrategy) -> dict[str, Any]:
        return {
            "coin": coin.symbol.replace("USDT", ""),
            "symbol": coin.symbol,
            "price": round(coin.price, 8),
            "pctGain": round(coin.best_pct, 2),
            "pct1m": round(coin.pct_1m, 2),
            "pct3m": round(coin.pct_3m, 2),
            "pct5m": round(coin.pct_5m, 2),
            "pct15m": round(coin.pct_15m, 2),
            "pct24h": round(coin.pct_24h, 2),
            "volume24h": round(coin.quote_vol_24h, 2),
            "fundingRate": round(coin.funding_rate, 6) if coin.funding_rate is not None else None,
            "direction": "up" if coin.pct_24h > 0.05 else "down" if coin.pct_24h < -0.05 else "flat",
            "timeframe": coin.best_tf,
            "highestPrice": round(coin.highest_price or 0, 8),
            "retracePct": round(coin.retrace_pct, 2),
            "status": coin.status,
            "unrealizedPnl": round(coin.unrealized_pnl, 2),
        }

    def _prune_history(self, coin: CoinStrategy, now_ms: int) -> None:
        cutoff = now_ms - 16 * 60 * 1000
        while coin._history and coin._history[0].ts_ms < cutoff:
            coin._history.popleft()

    def _price_at(self, coin: CoinStrategy, now_ms: int, minutes: int) -> float | None:
        target = now_ms - minutes * 60 * 1000
        for pt in coin._history:
            if pt.ts_ms >= target:
                return pt.price
        return coin._history[0].price if coin._history else None

    def _rolling_pcts(self, coin: CoinStrategy, now_ms: int) -> tuple[float, float, float, float]:
        out: list[float] = []
        for m in TIMEFRAMES_MIN:
            old = self._price_at(coin, now_ms, m)
            if old and old > 0:
                out.append(((coin.price - old) / old) * 100.0)
            else:
                out.append(0.0)
        return out[0], out[1], out[2], out[3]

    def _best_move(self, coin: CoinStrategy) -> tuple[float, str]:
        pairs = [
            (coin.pct_1m, "1m"),
            (coin.pct_3m, "3m"),
            (coin.pct_5m, "5m"),
            (coin.pct_15m, "15m"),
        ]
        best = max(pairs, key=lambda x: x[0])
        return best[0], best[1]

    def _qty_for(self, symbol: str, price: float, leverage: int, partition_pct: float) -> float:
        if price <= 0:
            return 0.001
        margin_usd = self._partition_usd * partition_pct / 100.0
        notional = margin_usd * leverage
        qty = notional / price
        try:
            spec = self._connector.symbol_spec(symbol, pip_size=0.01)
            step = float(spec.get("stepSize") or 0.001)
            min_q = float(spec.get("minQty") or 0.001)
            from binance_connector import round_to_step

            qty = max(min_q, round_to_step(qty, step))
            # MARKET_LOT_SIZE clamp — never -4005 on Long1 then ride naked short to invalidation.
            mmax = float(spec.get("marketMaxQty") or spec.get("maxQty") or 0)
            if mmax > 0 and qty > mmax:
                qty = round_to_step(mmax, step)
                if qty > mmax:
                    qty = max(min_q, round_to_step(mmax - step, step))
        except Exception:
            qty = max(0.001, round(qty, 3))
        return qty

    def _open_margin_usd(self, coin: CoinStrategy) -> float:
        """Margin already committed on this symbol at the locked leg leverages."""
        total = 0.0
        if coin.short and coin.short.entry > 0 and coin.short.qty > 0:
            total += abs(float(coin.short.qty) * float(coin.short.entry)) / float(SHORT_LEVERAGE)
        if coin.long1 and coin.long1.entry > 0 and coin.long1.qty > 0:
            total += abs(float(coin.long1.qty) * float(coin.long1.entry)) / float(LONG1_LEVERAGE)
        if coin.long2 and coin.long2.entry > 0 and coin.long2.qty > 0:
            total += abs(float(coin.long2.qty) * float(coin.long2.entry)) / float(LONG2_LEVERAGE)
        return total

    def _qty_for_room(
        self,
        coin: CoinStrategy,
        symbol: str,
        price: float,
        leverage: int,
        partition_pct: float,
    ) -> float:
        """Requested leg size, clipped so committed margin cannot pass $100."""
        self._force_locked_partition_usd(persist=False)
        wanted = float(self._partition_usd) * float(partition_pct) / 100.0
        room = max(0.0, float(LOCKED_PARTITION_USD) - self._open_margin_usd(coin))
        use = min(wanted, room)
        if use < 1.0:
            log.warning(
                "scanner %s skip leg — $%.0f partition already committed %.2f",
                symbol,
                LOCKED_PARTITION_USD,
                self._open_margin_usd(coin),
            )
            return 0.0
        full = self._qty_for(symbol, price, leverage, partition_pct)
        if wanted <= 0 or full <= 0:
            return 0.0
        return full * (use / wanted)

    def max_manual_open_qty(self, symbol: str, side: str, price: float) -> float:
        """Hard ceiling for manual desk opens — locked $100 partition stack (Sep23-25).

        SELL/short: 50% @ 5x. BUY: one recovery leg 40% @ 10x. Never AAVE-sized desk bombs.
        """
        self._force_locked_partition_usd(persist=False)
        side_u = (side or "").upper()
        px = float(price or 0)
        if px <= 0:
            return 0.0
        if side_u == "SELL":
            return float(self._qty_for(symbol, px, SHORT_LEVERAGE, self._short_pct))
        if side_u == "BUY":
            return float(self._qty_for(symbol, px, LONG1_LEVERAGE, self._long1_pct))
        return 0.0

    def clamp_manual_open_qty(self, symbol: str, side: str, price: float, requested_qty: float) -> tuple[float, bool]:
        """Return (qty, rejected). rejected=True when request exceeds locked partition max.

        Residual-aware: existing exchange SHORT/LONG counts against the $100 partition
        ceiling so repeated desk taps cannot stack past the lock.
        """
        max_q = self.max_manual_open_qty(symbol, side, price)
        req = float(requested_qty or 0)
        if max_q <= 0 or req <= 0:
            return 0.0, True
        side_u = (side or "").upper()
        sym = symbol.upper()
        live = 0.0
        try:
            if side_u == "SELL":
                fn = getattr(self._connector, "exchange_short_qty", None)
                if callable(fn):
                    live = float(fn(sym) or 0)
            elif side_u == "BUY":
                fn = getattr(self._connector, "exchange_long_qty", None)
                if callable(fn):
                    live = float(fn(sym) or 0)
        except Exception as e:
            log.warning("clamp_manual_open_qty residual %s: %s — reject", sym, e)
            return 0.0, True
        room = max(0.0, max_q - live)
        if room <= 1e-12:
            return 0.0, True
        if req > room * 1.02:
            return room, True
        return min(req, room), False

    def _execute_pending_short(self, coin: CoinStrategy) -> None:
        """Fire the primary short once per entry signal — never re-send on every tick."""
        sym = coin.symbol
        if not self._entry_signal_ok(coin):
            return
        ok, _ = self._order_session_ok()
        if not ok or sym in self._in_flight or coin.short:
            return
        signal_id = f"{sym}_SHORT_{coin.entry_signal_key or coin.last_update_ms}"
        if coin.submitted_entry_signal_id == signal_id:
            entry = coin.price
            qty = self._qty_for(sym, entry, SHORT_LEVERAGE, self._short_pct)
            tp = entry * (1.0 - SHORT_TP_PCT / 100.0)
            if not self._recover_primary_short_entry(coin, sym, qty, entry, tp):
                self._clear_stale_submit(coin, "entry")
            return
        if self._one_at_a_time and self._has_open_strategy() and self._global_active_symbol() != sym:
            self._maybe_execute_best_pending()
            return
        self._try_open_short_entry(coin)

    @_defer_when_book_unknown
    def _try_open_short_entry(self, coin: CoinStrategy) -> None:
        sym = coin.symbol
        if coin.short:
            return
        if not self._entry_signal_ok(coin):
            return
        block = self._new_exposure_block()
        if block:
            self._last_exec_error = f"{sym}: {block}"
            return
        if sym in self._in_flight:
            return
        if self._one_at_a_time:
            active = self._global_active_symbol()
            if active and active != sym:
                return
        if self._in_entry_cooldown(sym):
            log.info("scanner SHORT cooldown %s — skip re-entry", sym)
            return
        if not self._liquidity_ok(coin):
            self._last_exec_error = f"{sym}: liquidity_below_min"
            return
        if pair_gate.is_close_pending(sym):
            return
        # Never open a primary short into an orphan long — reconcile flattens those first.
        if self._exchange_has_orphan_long(sym):
            log.warning("scanner SHORT blocked %s: orphan exchange long open", sym)
            self._last_exec_error = f"{sym}: orphan_exchange_long"
            return
        # Never stack scanner Short on top of an existing exchange short (manual or orphan).
        if self._exchange_has_short(sym):
            log.warning("scanner SHORT blocked %s: exchange short already open", sym)
            self._last_exec_error = f"{sym}: exchange_short_already_open"
            # Adopt the existing short so we manage it instead of waiting to stack.
            try:
                qty = float(getattr(self._connector, "exchange_short_qty", lambda _s: 0)(sym) or 0)
                leg = self._exchange_short_leg(sym) or {}
                entry = float(leg.get("price_open") or coin.price or 0)
                if qty > 1e-12 and entry > 0:
                    tp = entry * (1.0 - SHORT_TP_PCT / 100.0)
                    self._recover_primary_short_entry(coin, sym, qty, entry, tp)
            except Exception as e:
                log.warning("scanner SHORT adopt %s: %s", sym, e)
            return
        ok_iso, _ = pair_gate.can_open(sym, self._global_active_symbol, self._exchange_positions_for_gate)
        if not ok_iso:
            return
        if not getattr(self._connector.cfg, "paper", False):
            ok_hedge, hedge_err = self._connector.ensure_hedge_mode()
            if not ok_hedge:
                self._last_exec_error = f"{sym}: hedge_mode_required:{hedge_err}"
                log.warning("scanner SHORT blocked %s: %s", sym, hedge_err)
                return
        self._in_flight.add(sym)
        signal_id = f"{sym}_SHORT_{coin.entry_signal_key or coin.last_update_ms}"
        try:
            entry = coin.price
            qty = self._qty_for_room(coin, sym, entry, SHORT_LEVERAGE, self._short_pct)
            if qty <= 0:
                return
            tp = entry * (1.0 - SHORT_TP_PCT / 100.0)
            if coin.submitted_entry_signal_id == signal_id:
                if not self._recover_primary_short_entry(coin, sym, qty, entry, tp):
                    self._clear_stale_submit(coin, "entry")
                return
            coin.submitted_entry_signal_id = signal_id
            coin.entry_submit_ms = int(time.time() * 1000)
            # Permanent: naked short must be 5x BEFORE the order. Binance cannot reduce later.
            if hasattr(self._connector, "ensure_exchange_leverage"):
                if not self._connector.ensure_exchange_leverage(sym, SHORT_LEVERAGE):
                    self._last_exec_error = f"{sym}: leverage_5x_prepare_failed"
                    log.warning("scanner SHORT aborted %s — could not prepare exchange 5x", sym)
                    coin.status = STATUS_PENDING
                    return
            signal = ExecutionSignal(
                symbol=sym,
                side="SELL",
                quantity=qty,
                reference_price=entry,
                leverage=SHORT_LEVERAGE,
                magic=MAGIC_SHORT,
                leg="SHORT",
                tp=tp,
                sl=entry * (1.0 + PAIR_INVALIDATION_PCT / 100.0) if EXCHANGE_STOP_ENABLED else None,
                signal_id=signal_id,
                signal_ts_ms=int(time.time() * 1000),
                partition_usd=self._partition_usd,
                partition_pct=self._short_pct,
                margin_type="ISOLATED",
            )
            # Audit line for the strategy sentinel: every entry's rule inputs, as the bot saw them.
            log.info(
                "ENTRY_CONTEXT coin=%s variant=%s pct24h=%.3f vol24h=%.0f qual=%.3f retrace=%.3f price=%s tp=%s",
                sym, SCANNER_VARIANT, float(coin.pct_24h or 0.0), float(coin.quote_vol_24h or 0.0),
                float(coin.qualifying_pct or 0.0), float(coin.retrace_pct or 0.0), entry, tp,
            )
            self._emit_signal(coin, "executing")
            r = self._engine.execute(signal)
            self._last_exec_latency_ms = r.latency_ms or None
            if r.ok:
                fill = float(r.fill_price or entry)
                fill_qty = float(r.quantity or qty)
                # Prefer live exchange qty so partial fills / rounding do not desync closes.
                try:
                    ex_qty = float(getattr(self._connector, "exchange_short_qty", lambda _s: 0)(sym) or 0)
                    if ex_qty > fill_qty:
                        fill_qty = ex_qty
                except Exception:
                    pass
                tp = fill * (1.0 - SHORT_TP_PCT / 100.0)
                coin.short = LegPosition("SELL", fill, fill_qty, SHORT_LEVERAGE, MAGIC_SHORT, tp)
                coin.status = STATUS_SHORT
                coin.short_trough_price = fill
                coin.short_adverse_peak_pct = 0.0
                coin.long1_was_closed = False
                coin.long2_was_closed = False
                coin.long1_peak_price = None
                coin.long2_peak_price = None
                self._mark_short_opened(coin, sym)
                self._snapshot_symbol_legs_to_sticky(coin)
                self._last_exec_error = None
                self._emit_signal(coin, "entered")
                log.info("scanner SHORT %s qty=%s @ %s order=%s latency_ms=%s", sym, fill_qty, fill, r.order_id, r.latency_ms)
            elif r.stage in ("duplicate", "in_flight") or "duplicate" in str(r.error or "").lower():
                if not self._recover_primary_short_entry(coin, sym, qty, entry, tp):
                    self._last_exec_error = None
                    log.info("scanner %s entry already submitted (%s) — skipping re-send", sym, r.stage or r.error)
            else:
                # Sticky submit: do not clear on transient failure — recover if filled, else wait TTL.
                if r.stage == "uncertain_fill":
                    self._resend_after_ttl.add((sym, "entry"))
                if not self._recover_primary_short_entry(coin, sym, qty, entry, tp):
                    self._clear_stale_submit(coin, "entry")
                err = str(r.error or "order_failed")
                self._last_exec_error = f"{sym}: {err}"
                log.warning("scanner SHORT failed %s: %s latency_ms=%s", sym, err, r.latency_ms)
                if not coin.short:
                    coin.status = STATUS_PENDING
        finally:
            self._in_flight.discard(sym)

    @_defer_when_book_unknown
    def _try_open_long1(self, coin: CoinStrategy) -> None:
        sym = coin.symbol
        if not self._long1_entry_allowed(coin):
            return
        if sym in self._in_flight:
            return
        if pair_gate.is_close_pending(sym):
            return
        self._in_flight.add(sym)
        signal_id = f"{sym}_LONG1_{coin.entry_signal_key or coin.last_update_ms}"
        try:
            entry = coin.price
            qty = self._qty_for_room(coin, sym, entry, LONG1_LEVERAGE, self._long1_pct)
            if qty <= 0:
                return
            tp = entry * (1.0 + LONG_TP_PCT / 100.0)
            if coin.submitted_long1_signal_id == signal_id:
                if coin.long1:
                    return
                if not self._recover_long1_entry(coin, sym, qty, entry, tp):
                    self._clear_stale_submit(coin, "long1")
                return
            coin.submitted_long1_signal_id = signal_id
            coin.long1_submit_ms = int(time.time() * 1000)
            # Raise to 10x only immediately before LONG1 (increase OK with open short).
            if hasattr(self._connector, "ensure_exchange_leverage"):
                self._connector.ensure_exchange_leverage(sym, LONG1_LEVERAGE)
            signal = ExecutionSignal(
                symbol=sym,
                side="BUY",
                quantity=qty,
                reference_price=entry,
                leverage=LONG1_LEVERAGE,
                magic=MAGIC_LONG1,
                leg="LONG1",
                tp=tp,
                signal_id=signal_id,
                signal_ts_ms=int(time.time() * 1000),
                partition_usd=self._partition_usd,
                partition_pct=self._long1_pct,
                margin_type="ISOLATED",
            )
            self._emit_signal(coin, "long1_executing")
            r = self._engine.execute(signal)
            self._last_exec_latency_ms = r.latency_ms or None
            if r.ok:
                fill = float(r.fill_price or entry)
                tp = fill * (1.0 + LONG_TP_PCT / 100.0)
                coin.long1 = LegPosition("BUY", fill, float(r.quantity or qty), LONG1_LEVERAGE, MAGIC_LONG1, tp)
                coin.status = STATUS_LONG1
                coin.long1_peak_price = fill
                self._mark_long1_opened(coin, sym)
                self._snapshot_symbol_legs_to_sticky(coin)
                self._last_exec_error = None
                self._emit_signal(coin, "long1_entered")
                log.info("scanner LONG1 %s qty=%s @ %s order=%s latency_ms=%s", sym, qty, fill, r.order_id, r.latency_ms)
            elif r.stage in ("duplicate", "in_flight") or "duplicate" in str(r.error or "").lower():
                if not self._recover_long1_entry(coin, sym, qty, entry, tp):
                    log.info("scanner %s long1 already submitted (%s) — skipping re-send", sym, r.stage or r.error)
            else:
                if r.stage == "uncertain_fill":
                    self._resend_after_ttl.add((sym, "long1"))
                if not self._recover_long1_entry(coin, sym, qty, entry, tp):
                    self._clear_stale_submit(coin, "long1")
                err = str(r.error or "order_failed")
                self._last_exec_error = f"{sym} LONG1: {err}"
                log.warning("scanner LONG1 failed %s: %s latency_ms=%s", sym, err, r.latency_ms)
        finally:
            self._in_flight.discard(sym)

    @_defer_when_book_unknown
    def _try_open_long2(self, coin: CoinStrategy) -> None:
        sym = coin.symbol
        if not self._long2_entry_allowed(coin):
            return
        if sym in self._in_flight:
            return
        if pair_gate.is_close_pending(sym):
            return
        self._in_flight.add(sym)
        signal_id = f"{sym}_LONG2_{coin.entry_signal_key or coin.last_update_ms}"
        try:
            entry = coin.price
            qty = self._qty_for_room(coin, sym, entry, LONG2_LEVERAGE, self._long2_pct)
            if qty <= 0:
                return
            tp = entry * (1.0 + LONG_TP_PCT / 100.0)
            if coin.submitted_long2_signal_id == signal_id:
                if coin.long2:
                    return
                if not self._recover_long2_entry(coin, sym, qty, entry, tp):
                    self._clear_stale_submit(coin, "long2")
                return
            coin.submitted_long2_signal_id = signal_id
            coin.long2_submit_ms = int(time.time() * 1000)
            if hasattr(self._connector, "ensure_exchange_leverage"):
                self._connector.ensure_exchange_leverage(sym, LONG2_LEVERAGE)
            signal = ExecutionSignal(
                symbol=sym,
                side="BUY",
                quantity=qty,
                reference_price=entry,
                leverage=LONG2_LEVERAGE,
                magic=MAGIC_LONG2,
                leg="LONG2",
                tp=tp,
                signal_id=signal_id,
                signal_ts_ms=int(time.time() * 1000),
                partition_usd=self._partition_usd,
                partition_pct=self._long2_pct,
                margin_type="ISOLATED",
            )
            self._emit_signal(coin, "long2_executing")
            r = self._engine.execute(signal)
            self._last_exec_latency_ms = r.latency_ms or None
            if r.ok:
                fill = float(r.fill_price or entry)
                tp = fill * (1.0 + LONG_TP_PCT / 100.0)
                coin.long2 = LegPosition("BUY", fill, float(r.quantity or qty), LONG2_LEVERAGE, MAGIC_LONG2, tp)
                coin.long2_peak_price = fill
                coin.status = STATUS_LONG2
                self._mark_long2_opened(coin)
                self._snapshot_symbol_legs_to_sticky(coin)
                self._last_exec_error = None
                self._emit_signal(coin, "long2_entered")
                log.info("scanner LONG2 %s qty=%s @ %s order=%s latency_ms=%s", sym, qty, fill, r.order_id, r.latency_ms)
            elif r.stage in ("duplicate", "in_flight") or "duplicate" in str(r.error or "").lower():
                if not self._recover_long2_entry(coin, sym, qty, entry, tp):
                    log.info("scanner %s long2 already submitted (%s) — skipping re-send", sym, r.stage or r.error)
            else:
                if r.stage == "uncertain_fill":
                    self._resend_after_ttl.add((sym, "long2"))
                if not self._recover_long2_entry(coin, sym, qty, entry, tp):
                    self._clear_stale_submit(coin, "long2")
                err = str(r.error or "order_failed")
                self._last_exec_error = f"{sym} LONG2: {err}"
                log.warning("scanner LONG2 failed %s: %s latency_ms=%s", sym, err, r.latency_ms)
        finally:
            self._in_flight.discard(sym)

    def _try_open_recovery_long(self, coin: CoinStrategy) -> None:
        if coin.long1 is None and not coin.long1_was_closed:
            self._try_open_long1(coin)
        elif coin.long2 is None:
            self._try_open_long2(coin)

    def _try_open_short(self, coin: CoinStrategy) -> None:
        self._try_open_short_entry(coin)

    def _try_open_long(self, coin: CoinStrategy, leg: int) -> None:
        if leg == 1:
            self._try_open_long1(coin)
        elif leg == 2:
            self._try_open_long2(coin)

    def _leg_pnl(self, leg: LegPosition, price: float) -> float:
        if leg.side == "BUY":
            return (price - leg.entry) * leg.qty
        return (leg.entry - price) * leg.qty

    def _marks_plausible(self, coin: CoinStrategy, price: float) -> bool:
        """Reject a mark that cannot belong to this symbol's open legs."""
        if price <= 0:
            return False
        for leg in (coin.short, coin.long1, coin.long2):
            if leg is None:
                continue
            entry = float(leg.entry or 0)
            if entry <= 0:
                return False
            if abs(price - entry) / entry > 0.45:
                return False
        return True

    def _partition_loss_hit(self, coin: CoinStrategy, price: float) -> bool:
        """True when this symbol's floating loss has used up the $100 partition."""
        if not (coin.short or coin.long1 or coin.long2):
            return False
        if not self._marks_plausible(coin, price):
            return False
        return float(coin.unrealized_pnl) <= -float(LOCKED_PARTITION_USD)

    def _manage_positions(self, coin: CoinStrategy) -> None:
        if not self._ensure_pair_coherence(coin):
            return

        sym = coin.symbol
        # A close that keeps failing is retried on a backoff; no new hedge arms meanwhile.
        close_blocked = self._close_backoff_active(sym)
        if (coin.short or coin.long1 or coin.long2) and not getattr(self._connector.cfg, "paper", False):
            if hasattr(self._connector, "ensure_exchange_leverage"):
                from leverage_policy import symbol_exchange_leverage

                has_long = bool(coin.long1) or bool(coin.long2)
                # Sep23 lock: naked short target = 5x. 10x only while Long1/Long2 are live.
                # (Binance may refuse reduce on open isolated — connector keeps current;
                # never *request* 10x on a naked short.)
                target = symbol_exchange_leverage(has_recovery_long=has_long)
                self._connector.ensure_exchange_leverage(sym, target)
                # Permanent: naked short stuck at 10x (Binance refuses reduce) → flatten.
                # Detect via connector reduce_blocked cache set by ensure_exchange_leverage.
                if coin.short and not has_long and not close_blocked and target <= SHORT_LEVERAGE:
                    fail_cache = getattr(self._connector, "_leverage_fail_cache", None) or {}
                    blocked_at = float(fail_cache.get((sym, "reduce_blocked")) or 0.0)
                    if blocked_at > 0 and (time.time() - blocked_at) < 300.0:
                        log.error(
                            "scanner %s NAKED_LEVERAGE_LOCK — exchange refuses 5x with open naked short; flattening",
                            sym,
                        )
                        self._close_all(coin, "NAKED_LEVERAGE_LOCK", force=True)
                        return

        price = coin.price
        if not coin.short and not coin.long1 and not coin.long2:
            coin.unrealized_pnl = 0.0
            return

        short_pnl = self._leg_pnl(coin.short, price) if coin.short else 0.0
        long1_pnl = self._leg_pnl(coin.long1, price) if coin.long1 else 0.0
        long2_pnl = self._leg_pnl(coin.long2, price) if coin.long2 else 0.0
        coin.unrealized_pnl = short_pnl + long1_pnl + long2_pnl
        if self._partition_loss_hit(coin, price):
            log.error(
                "scanner %s PARTITION_LOSS pnl=%.4f breaches $%.0f partition — flattening",
                sym,
                coin.unrealized_pnl,
                LOCKED_PARTITION_USD,
            )
            self._close_all(coin, "PARTITION_LOSS", force=True)
            return
        cost_buf = self._exit_cost_buffer_usd()

        if self._effective_smart_exit_pct() > 0 and self._partition_usd > 0:
            smart_target = (
                self._partition_usd * self._effective_smart_exit_pct() / 100.0 + cost_buf
            )
            # Naked short still eligible for Long 1 — let the hard TP (-2.5%) handle winners;
            # smart-exit was closing small moves before any +2% recovery pump.
            hedges_open = bool(coin.long1 or coin.long2)
            # Locked Sep 23–25 discipline: with hedges open, only SMART_EXIT when primary short
            # is already in profit. Stops mark-green / fill-red flattens while short is underwater.
            short_ok_for_smart = (not hedges_open) or (not self._short_underwater(coin))
            if (
                coin.unrealized_pnl >= smart_target
                and short_ok_for_smart
                and not (self._recovery_still_eligible(coin) and coin.long1 is None and coin.long2 is None)
            ):
                log.info(
                    "scanner %s SMART_EXIT pnl=%.4f target=%.4f hedges=%s short_underwater=%s",
                    sym,
                    coin.unrealized_pnl,
                    smart_target,
                    hedges_open,
                    self._short_underwater(coin) if coin.short else False,
                )
                # Mandatory risk-reduce — never defer behind close_backoff.
                self._close_all(coin, "SMART_EXIT", force=True)
                return

        if coin.short:
            adverse = self._short_adverse_pct(coin)
            if adverse > coin.short_adverse_peak_pct:
                coin.short_adverse_peak_pct = adverse

        # During failed-close backoff / close_pending: block new risk-increasing hedges.
        arm_hedges = not close_blocked and not pair_gate.is_close_pending(sym)
        from binance_connector import PositionsUnavailable

        try:
            if coin.short and coin.long1 is None and arm_hedges and self._long1_entry_allowed(coin):
                self._try_open_long1(coin)

            if coin.short and coin.long2 is None and arm_hedges and self._long2_entry_allowed(coin):
                self._try_open_long2(coin)
        except PositionsUnavailable as e:
            # Unconfirmed book: add no risk, but fall through so the exits below still run.
            log.debug("scanner %s hedge arm deferred — %s", sym, e)

        # Track hedge peaks always (for when short later goes into profit).
        if coin.long1:
            if coin.long1_peak_price is None or price > coin.long1_peak_price:
                coin.long1_peak_price = price
        if coin.long2:
            if coin.long2_peak_price is None or price > coin.long2_peak_price:
                coin.long2_peak_price = price

        # INVALIDATION / RESCUE always force through backoff — account protection first.
        if coin.short and self._pair_invalidation_hit(coin):
            log.info(
                "scanner %s INVALIDATION adverse=%.2f%% >= %.2f%%",
                sym,
                self._short_adverse_pct(coin),
                PAIR_INVALIDATION_PCT,
            )
            self._close_all(coin, "INVALIDATION", force=True)
            return
        if coin.short and self._hedge_rescue_ready(coin, price):
            log.info(
                "scanner %s RESCUE long covers short+buffer pnl=%.4f",
                sym,
                coin.unrealized_pnl,
            )
            self._close_all(coin, "RESCUE", force=True)
            return
        if coin.short and self._hedged_hold_expired(coin):
            log.info(
                "scanner %s PAIR_TIME hedge episode open %.1fh >= %.1fh pnl=%.4f",
                sym,
                (int(time.time() * 1000) - coin.short_opened_ms) / 3_600_000.0,
                HEDGED_MAX_HOLD_MS / 3_600_000.0,
                coin.unrealized_pnl,
            )
            self._close_all(coin, "PAIR_TIME", force=True)
            return

        if close_blocked:
            pass
        elif coin.short and (coin.long1 or coin.long2) and not self._solo_hedge_exit_allowed(coin):
            # Paired hold: underwater OR post-Long1 hedge episode — no solo hedge dump.
            pass
        else:
            # Pre-hedge-episode only: independent hedge TP / 0.5% peak trail when short is green.
            if coin.long1:
                if coin.long1.tp_price and price >= coin.long1.tp_price:
                    self._try_close_hedge_leg(coin, "long1", "LONG1_TP")
                else:
                    peak = float(coin.long1_peak_price or price)
                    pullback_pct = self._long_hedge_pullback_pct(peak, price)
                    if pullback_pct >= self._effective_long_pullback_pct():
                        log.info(
                            "scanner %s LONG1_PULLBACK %.2f%% (peak=%s price=%s entry=%s)",
                            coin.symbol,
                            pullback_pct,
                            peak,
                            price,
                            coin.long1.entry,
                        )
                        self._try_close_hedge_leg(coin, "long1", "LONG1_PULLBACK")

            if coin.long2:
                if coin.long2.tp_price and price >= coin.long2.tp_price:
                    self._try_close_hedge_leg(coin, "long2", "LONG2_TP")
                else:
                    peak = float(coin.long2_peak_price or price)
                    pullback_pct = self._long_hedge_pullback_pct(peak, price)
                    if pullback_pct >= self._effective_long_pullback_pct():
                        log.info(
                            "scanner %s LONG2_PULLBACK %.2f%% (peak=%s price=%s entry=%s)",
                            coin.symbol,
                            pullback_pct,
                            peak,
                            price,
                            coin.long2.entry,
                        )
                        self._try_close_hedge_leg(coin, "long2", "LONG2_PULLBACK")

        # Primary short: hard TP at -2.5%; trail only after profitable MFE.
        # INVALIDATION above caps adverse bleed (replaces the old "no hard stop" hole).
        if coin.short:
            if coin.short_trough_price is None or price < coin.short_trough_price:
                coin.short_trough_price = price
            if close_blocked:
                return
            short_exit_reason = ""
            if coin.short.tp_price and price <= coin.short.tp_price:
                short_exit_reason = "SHORT_TP"
            elif self._short_pullback_allowed(coin, price):
                trough = float(coin.short_trough_price or price)
                bounce_pct = ((price - trough) / trough) * 100.0 if trough > 0 else 0.0
                log.info(
                    "scanner %s SHORT_PULLBACK %.2f%% (trough=%s price=%s entry=%s)",
                    coin.symbol,
                    bounce_pct,
                    trough,
                    price,
                    coin.short.entry,
                )
                short_exit_reason = "SHORT_PULLBACK"
            if short_exit_reason:
                # Hedged hard-TP must not flatten a net-red episode (60d factual leak:
                # naked SHORT_TP +$5.80 / 100% win; hedged SHORT_TP −$14.6 / 0% win).
                # Same net gate as SHORT_PULLBACK; orphan longs still forbidden once we do close.
                if not self._hedged_short_exit_net_ok(coin):
                    now_m = time.monotonic()
                    last = float(getattr(self, "_defer_tp_log_mono", 0.0) or 0.0)
                    if now_m - last >= 30.0:
                        self._defer_tp_log_mono = now_m
                        log.info(
                            "scanner %s defer %s — hedges open net=%.4f < cost_buf=%.4f "
                            "(paired hold until RESCUE/INVALIDATION/SMART_EXIT/PARTITION_LOSS)",
                            sym,
                            short_exit_reason,
                            coin.unrealized_pnl,
                            self._exit_cost_buffer_usd(),
                        )
                    return
                # Recovery longs may never outlive the primary short.
                self._close_all(coin, short_exit_reason)
                return

    def _safe_recovery_close_qty(
        self,
        symbol: str,
        close_vol: float,
        sibling_qty: float,
    ) -> float | None:
        """
        Cap a Long1/Long2 partial close so the sibling share of the shared LONG survives.

        Returns the safe close qty, or None when the close must be refused to avoid a wipe.
        AKEUSDT regression: never close more than (exchange_long - sibling_qty).
        """
        sym = symbol.upper()
        qty = max(float(close_vol or 0), 0.0)
        if qty <= 0:
            return None
        if getattr(self._connector.cfg, "paper", False):
            return qty
        ex_long = 0.0
        fn = getattr(self._connector, "exchange_long_qty", None)
        if callable(fn):
            ex_long = float(fn(sym) or 0)
        sib = max(float(sibling_qty or 0), 0.0)
        max_close = max(0.0, ex_long - sib)
        if max_close > 1e-12:
            if qty > max_close + 1e-12:
                log.warning(
                    "scanner %s close_vol capped %.6f -> %.6f to preserve sibling",
                    sym,
                    qty,
                    max_close,
                )
            return min(qty, max_close)
        if ex_long > 1e-12:
            log.warning(
                "scanner %s refuse close — cannot preserve sibling long qty",
                sym,
            )
            return None
        return qty

    def _close_leg(self, coin: CoinStrategy, leg_name: str, reason: str = "", *, force: bool = False) -> None:
        sym = coin.symbol
        if not force and self._close_backoff_active(sym):
            return
        if leg_name == "long1":
            leg = coin.long1
        elif leg_name == "long2":
            leg = coin.long2
        elif leg_name == "short":
            leg = coin.short
        else:
            leg = None
        if not leg:
            return
        # The primary short can never be closed alone — that would orphan the recovery longs.
        if leg_name == "short" and (coin.long1 or coin.long2):
            self._close_all(coin, f"{reason or 'SHORT_CLOSE'}_ORPHAN_FLATTEN", force=force)
            return
        reopen_after_wipe = False
        pair_gate.begin_close(sym)
        try:
            # Primary short: flatten the full SHORT side (dust-safe).
            # Recovery Long 1 / Long 2 share the exchange LONG — close only this leg's qty
            # while the sibling recovery leg is still open, or the sibling gets wiped.
            sibling_long = None
            if leg_name == "long1":
                sibling_long = coin.long2
            elif leg_name == "long2":
                sibling_long = coin.long1
            close_vol: float | None = None
            if leg.side == "BUY" and sibling_long is not None:
                close_vol = max(float(leg.qty or 0), 0.0)
                if close_vol <= 0:
                    log.warning("scanner close leg %s %s: missing qty with sibling long open", sym, leg_name)
                    return
                safe = self._safe_recovery_close_qty(sym, close_vol, float(sibling_long.qty or 0))
                if safe is None:
                    return
                close_vol = safe

            if hasattr(self._connector, "close_by_position_side"):
                if leg.side == "SELL":
                    r = self._connector.close_by_position_side(sym, "SHORT", None)
                else:
                    r = self._connector.close_by_position_side(sym, "LONG", close_vol)
            else:
                r = self._connector.close_leg(sym, leg.magic, close_vol)
            if not r.get("ok"):
                log.warning("scanner close leg failed %s %s: %s", sym, leg_name, r.get("error") or r)
                self._note_close_failure(sym, f"{leg_name}:{r.get('error') or 'close_leg_failed'}")
                self._record_exit_outcome(
                    symbol=sym,
                    reason=reason or leg_name,
                    ok=False,
                    status="rejected",
                    detail=str(r.get("error") or "close_leg_failed"),
                    remaining=r.get("remaining_qty") or r.get("remaining"),
                )
                return
            # Live only: force-verify residual before clearing scanner state.
            if not getattr(self._connector.cfg, "paper", False):
                try:
                    force_pos = getattr(self._connector, "positions", None)
                    live_rows = force_pos(sym, force=True, bypass_rest_cool=True) if callable(force_pos) else []
                except Exception as e:
                    log.warning("scanner close leg %s %s verify unavailable: %s — keep state", sym, leg_name, e)
                    self._note_close_failure(sym, f"{leg_name}:verify_unavailable")
                    self._record_exit_outcome(
                        symbol=sym,
                        reason=reason or leg_name,
                        ok=False,
                        status="deferred",
                        detail=str(e),
                    )
                    return

                def _side_live(side_name: str) -> bool:
                    for p in live_rows or []:
                        vol = float(p.get("volume") or 0)
                        if vol <= 1e-12:
                            continue
                        pos_side = str(p.get("positionSide") or "").upper()
                        side = str(p.get("type") or p.get("side") or "").upper()
                        if side_name == "SHORT" and (
                            pos_side == "SHORT" or (side == "SELL" and pos_side != "LONG")
                        ):
                            return True
                        if side_name == "LONG" and (pos_side == "LONG" or side == "BUY"):
                            return True
                    return False

                if leg.side == "SELL" and _side_live("SHORT"):
                    log.warning("scanner close leg %s %s reported ok but SHORT still open — forcing", sym, leg_name)
                    try:
                        fr = (
                            self._connector.close_by_position_side(sym, "SHORT", None)
                            if hasattr(self._connector, "close_by_position_side")
                            else self._connector.close_position(sym, None)
                        )
                        if not fr.get("ok"):
                            self._note_close_failure(sym, f"{leg_name}:force_short_failed")
                            self._record_exit_outcome(
                                symbol=sym,
                                reason=reason or leg_name,
                                ok=False,
                                status="pending",
                                detail=str(fr.get("error") or "force_short_failed"),
                                remaining=fr.get("remaining"),
                            )
                            return
                        live_rows = force_pos(sym, force=True, bypass_rest_cool=True) if callable(force_pos) else []
                        if _side_live("SHORT"):
                            self._note_close_failure(sym, f"{leg_name}:short_residual")
                            self._record_exit_outcome(
                                symbol=sym,
                                reason=reason or leg_name,
                                ok=False,
                                status="pending",
                                detail="short_residual_after_force",
                            )
                            return
                    except Exception as e:
                        log.warning("scanner force flatten short %s: %s", sym, e)
                        self._note_close_failure(sym, f"{leg_name}:force_short_exc")
                        return
                elif leg.side == "BUY":
                    still_long = _side_live("LONG")
                    if sibling_long is None and still_long:
                        log.warning(
                            "scanner close leg %s %s reported ok but LONG still open — forcing long side",
                            sym,
                            leg_name,
                        )
                        try:
                            if hasattr(self._connector, "close_by_position_side"):
                                fr = self._connector.close_by_position_side(sym, "LONG", None)
                            else:
                                self._note_close_failure(sym, f"{leg_name}:no_force_long")
                                return
                            if not fr.get("ok"):
                                self._note_close_failure(sym, f"{leg_name}:force_long_failed")
                                self._record_exit_outcome(
                                    symbol=sym,
                                    reason=reason or leg_name,
                                    ok=False,
                                    status="pending",
                                    detail=str(fr.get("error") or "force_long_failed"),
                                )
                                return
                            live_rows = force_pos(sym, force=True, bypass_rest_cool=True) if callable(force_pos) else []
                            if _side_live("LONG"):
                                self._note_close_failure(sym, f"{leg_name}:long_residual")
                                return
                        except Exception as e:
                            log.warning("scanner force flatten long %s: %s", sym, e)
                            self._note_close_failure(sym, f"{leg_name}:force_long_exc")
                            return
                    elif sibling_long is not None and not still_long:
                        # Partial close took the whole long — sibling was wiped, not exited.
                        wiped = "long2" if leg_name == "long1" else "long1"
                        log.warning(
                            "scanner %s %s close flattened shared LONG — sibling %s wiped, will re-arm",
                            sym,
                            leg_name,
                            wiped,
                        )
                        if leg_name == "long1":
                            coin.long2 = None
                            coin.long2_peak_price = None
                            coin.long2_was_closed = False
                            coin.last_long2_exit_reason = "SIBLING_WIPE"
                            coin.submitted_long2_signal_id = ""
                            coin.long2_submit_ms = 0
                        else:
                            coin.long1 = None
                            coin.long1_peak_price = None
                            coin.long1_was_closed = False
                            coin.last_long1_exit_reason = "SIBLING_WIPE"
                            coin.submitted_long1_signal_id = ""
                            coin.long1_submit_ms = 0
            if leg_name == "short":
                coin.short = None
                coin.short_trough_price = None
                coin.short_was_closed = True
                coin.status = STATUS_CLOSED
            elif leg_name == "long1":
                coin.long1 = None
                coin.long1_peak_price = None
                coin.long1_was_closed = True
                coin.last_long1_exit_reason = reason or coin.last_long1_exit_reason or "LONG1_CLOSE"
                coin.status = STATUS_LONG2 if coin.long2 else (STATUS_SHORT if coin.short else STATUS_CLOSED)
            elif leg_name == "long2":
                coin.long2 = None
                coin.long2_peak_price = None
                coin.long2_was_closed = True
                coin.last_long2_exit_reason = reason or coin.last_long2_exit_reason or "LONG2_CLOSE"
                coin.status = STATUS_LONG1 if coin.long1 else (STATUS_SHORT if coin.short else STATUS_CLOSED)
            self._record_exit_outcome(
                symbol=sym,
                reason=reason or leg_name,
                ok=True,
                status="executed",
            )
            # Shared LONG went flat — drop any phantom recovery sibling.
            if leg.side == "BUY" and not getattr(self._connector.cfg, "paper", False):
                if not self._exchange_has_long(sym):
                    if coin.long1:
                        coin.long1 = None
                        coin.long1_peak_price = None
                        # Only mark closed if this close targeted long1; else sibling wipe.
                        if leg_name == "long1":
                            coin.long1_was_closed = True
                            if not coin.last_long1_exit_reason:
                                coin.last_long1_exit_reason = reason or "LONG1_CLOSE"
                        else:
                            coin.long1_was_closed = False
                            coin.last_long1_exit_reason = "SIBLING_WIPE"
                    if coin.long2:
                        coin.long2 = None
                        coin.long2_peak_price = None
                        if leg_name == "long2":
                            coin.long2_was_closed = True
                            if not coin.last_long2_exit_reason:
                                coin.last_long2_exit_reason = reason or "LONG2_CLOSE"
                        else:
                            coin.long2_was_closed = False
                            coin.last_long2_exit_reason = "SIBLING_WIPE"
                    coin.status = STATUS_SHORT if coin.short else STATUS_CLOSED
            self._clear_close_backoff(sym)
            self._refresh_exchange_tps(coin)
            self._connector.invalidate_positions_cache()
            if reason:
                log.info("scanner closed leg %s %s reason=%s", sym, leg_name, reason)
            reopen_after_wipe = (
                coin.short is not None
                and (
                    coin.last_long1_exit_reason == "SIBLING_WIPE"
                    or coin.last_long2_exit_reason == "SIBLING_WIPE"
                )
            )
        finally:
            pair_gate.end_close(sym)
        # Re-arm only after close_pending clears — otherwise opens are blocked.
        if reopen_after_wipe:
            self._repair_naked_short_hedges(coin)
            if coin.long1 is None and not coin.long1_was_closed and self._long1_entry_allowed(coin):
                self._try_open_long1(coin)
            if coin.long2 is None and not coin.long2_was_closed and self._long2_entry_allowed(coin):
                self._try_open_long2(coin)

    def _close_succeeded(self, close_result: dict[str, Any], symbol: str | None = None) -> bool:
        """Only treat flatten as success when exchange is actually flat (or already_flat)."""
        if close_result.get("note") == "already_flat":
            return True
        if not close_result.get("ok"):
            return False
        if close_result.get("error") == "partial_close_remaining_legs":
            return False
        if close_result.get("remaining"):
            return False
        sym = (symbol or "").upper()
        if sym and not getattr(self._connector.cfg, "paper", False):
            try:
                left = [
                    p
                    for p in (self._connector.positions(sym, force=True) or [])
                    if float(p.get("volume") or 0) > 1e-12
                ]
                if left:
                    return False
            except Exception as e:
                # Unconfirmed book ≠ flat — do not clear scanner state.
                log.warning("close success verify %s: %s", sym, e)
                return False
        return True

    def _close_all(self, coin: CoinStrategy, reason: str, *, force: bool = False) -> dict[str, Any]:
        sym = coin.symbol
        if not force and self._close_backoff_active(sym):
            return {"ok": False, "error": "close_backoff", "symbol": sym}
        pair_gate.begin_close(sym)
        t0 = time.perf_counter()
        close_result: dict[str, Any] = {"ok": True, "closed": [], "broker": "binance"}
        try:
            if getattr(self._connector.cfg, "paper", False):
                closed_legs: list[dict[str, Any]] = []
                all_ok = True
                if coin.short:
                    r = self._connector.close_leg(sym, coin.short.magic, coin.short.qty)
                    if r.get("ok"):
                        closed_legs.append({**r, "side": "SELL", "symbol": sym})
                    else:
                        all_ok = False
                for hedge in (coin.long1, coin.long2):
                    if not hedge:
                        continue
                    r = self._connector.close_leg(sym, hedge.magic, hedge.qty)
                    if r.get("ok"):
                        closed_legs.append({**r, "side": "BUY", "symbol": sym})
                    else:
                        all_ok = False
                close_result = {"ok": all_ok, "closed": closed_legs, "broker": "binance"}
            else:
                try:
                    # Permanent: closes must bypass weight/rest cool — never invent flat or stall exits.
                    live = self._connector.positions(sym, force=True, bypass_rest_cool=True)
                except Exception as e:
                    # 429/cool must NOT become already_flat (resets state while legs live).
                    log.warning("scanner close %s deferred — positions unavailable: %s", sym, e)
                    close_result = {
                        "ok": False,
                        "error": "positions_unavailable",
                        "detail": str(e),
                        "broker": "binance",
                    }
                    live = None
                if live is None:
                    pass
                elif live:
                    try:
                        close_result = self._connector.close_position(sym, None)
                    except Exception as e:  # noqa: BLE001
                        # Socket errors raised here skipped the backoff and the outcome record.
                        # State is kept, and the exchange decides what happens next.
                        log.warning("scanner close %s raised %s: %s", sym, type(e).__name__, e, exc_info=True)
                        close_result = {
                            "ok": False,
                            "error": f"close_raised:{type(e).__name__}",
                            "broker": "binance",
                        }
                else:
                    fail_cache = getattr(self._connector, "_leverage_fail_cache", None) or {}
                    blocked_at = float(fail_cache.get((sym, "reduce_blocked")) or 0.0)
                    if blocked_at > 0 and (time.time() - blocked_at) < 300.0 and reason in (
                        "SHORT_GONE_EXCHANGE",
                        "INVALIDATION_EXCHANGE",
                        "SHORT_TP_EXCHANGE",
                        "NAKED_LEVERAGE_LOCK",
                    ):
                        log.warning(
                            "scanner %s refuse already_flat during naked 10x lock reason=%s",
                            sym,
                            reason,
                        )
                        close_result = {
                            "ok": False,
                            "error": "naked_10x_unconfirmed_flat",
                            "broker": "binance",
                        }
                    else:
                        close_result = {"ok": True, "closed": [], "broker": "binance", "note": "already_flat"}
            if self._close_succeeded(close_result, sym):
                self._clear_close_backoff(sym)
                self._reset_coin_state(coin)
                self._arm_entry_cooldown(sym, reason or "scanner_close")
                self._connector.invalidate_positions_cache()
                latency_ms = round((time.perf_counter() - t0) * 1000, 1)
                close_result["latency_ms"] = float(close_result.get("latency_ms") or latency_ms)
                pair_gate.record_order(
                    symbol=sym,
                    side="CLOSE",
                    order_id=(close_result.get("closed") or [{}])[0].get("order") if close_result.get("closed") else None,
                    latency_ms=close_result["latency_ms"],
                    source="scanner",
                )
                self._record_exit_outcome(
                    symbol=sym,
                    reason=reason or "CLOSE_ALL",
                    ok=True,
                    status="executed",
                )
                log.info("scanner closed %s reason=%s latency_ms=%s", sym, reason, close_result["latency_ms"])
                self._bump_trades_closed()
                if self._one_at_a_time:
                    self._maybe_execute_best_pending()
            else:
                # Keep scanner state — live legs still open (e.g. -4131 partial).
                self._note_close_failure(sym, str(close_result.get("error") or reason))
                self._last_exec_error = f"{sym}: {close_result.get('error') or 'close_incomplete'}"
                self._record_exit_outcome(
                    symbol=sym,
                    reason=reason or "CLOSE_ALL",
                    ok=False,
                    status="pending" if close_result.get("remaining") else "rejected",
                    detail=str(close_result.get("error") or "close_incomplete"),
                    remaining=close_result.get("remaining"),
                )
                log.warning(
                    "scanner close incomplete %s reason=%s error=%s remaining=%s — state preserved",
                    sym,
                    reason,
                    close_result.get("error"),
                    close_result.get("remaining"),
                )
                close_result["ok"] = False
                close_result["error"] = close_result.get("error") or "close_incomplete"
            return close_result
        finally:
            pair_gate.end_close(sym)

    def _maybe_broadcast(self) -> None:
        if not self._on_snapshot:
            return
        now = time.time()
        # Throttle harder under miniTicker load so REST/login/WS ping stay responsive.
        min_gap = 1.0
        if now - self._last_broadcast < min_gap:
            return
        self._last_broadcast = now
        try:
            self._on_snapshot(self.full_snapshot())
        except Exception as e:
            log.warning("snapshot broadcast: %s", e)
