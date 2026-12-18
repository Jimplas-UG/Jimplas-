"""
Binance USD-M Futures REST bridge for BSV3.2.
Mirrors mt5_connector.py surface: status, bars, tick, order, positions.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import http.client
import json
import logging
import math
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("binance_connector")

MAINNET = "https://fapi.binance.com"
# Reopen the persistent order socket after this many idle seconds (server closes stale ones).
HTTP_KEEPALIVE_IDLE_S = float(os.environ.get("BINANCE_HTTP_KEEPALIVE_IDLE_S", "15"))
TESTNET = "https://testnet.binancefuture.com"
CLIENT_ID_PREFIX = "BSV32"
DEFAULT_MAGIC = 77002002
# Fallback price band when exchangeInfo has no PERCENT_PRICE multipliers for the symbol.
DEFAULT_PRICE_BAND_UP = 1.05
DEFAULT_PRICE_BAND_DOWN = 0.95
LIMIT_IOC_ATTEMPT_SLEEP_S = 0.06
LIMIT_IOC_MAX_ATTEMPTS = 12


class PositionsUnavailable(RuntimeError):
    """Signed positionRisk could not be confirmed (429/418/cool/network).

    This is NOT flat. Callers that flatten, retire legs, or reset leverage must
    defer — never treat an unavailable book as empty.
    """


def _truthy(v: str | None) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


def _float_or_none(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def _retry_after_seconds(v: Any) -> float | None:
    return _float_or_none(v)


# Sep quiet-REST edge: pause discretionary traffic early — 1900 still let bookTicker
# stampede to 3k+/min before the pause engaged (Oct 12–20 418/SHORT_GONE storm).
REST_WEIGHT_SOFT_LIMIT = 1600.0
REST_WEIGHT_HARD_LIMIT = 2100.0
# Full-book positionRisk on testnet returns used-weight ~1700–2800 for ONE call (Oct 27
# measured: every reconcile → HARD → 418). Mainnet docs say weight 5; testnet does not.
# Never hot-path full-book. Symbol-scoped is weight 5. Gate full-book to ≥2 min and low weight.
# Our orders and user-stream ORDER/ACCOUNT events invalidate the shared book immediately.
# Idle flat book can share longer — 10s share + 12s force-reconcile was enough to 418 alone.
POSITIONS_SHARE_S = 30.0
POSITIONS_SHARE_FLAT_S = 60.0
FULL_BOOK_MIN_INTERVAL_S = 120.0
FULL_BOOK_WEIGHT_GATE = 400.0
# Local reserve only — real testnet cost can be 2k+; interval gate stops a second call.
FULL_BOOK_EST_WEIGHT = 500.0
# Status/reconcile were re-hitting /account the instant a 75s pause ended → HARD loop.
# Testnet /fapi/v2/account alone returned used-weight ~2.3k–3.3k (Oct 27) — treat as bomb.
ACCOUNT_INFO_TTL_S = 120.0
ACCOUNT_BOOK_MIN_INTERVAL_S = 180.0
# Prefer WS / sticky mid — REST bookTicker every 2s was the #1 weight burner on FRA.
BOOK_TICKER_CACHE_TTL_S = 5.0
MARK_PRICE_CACHE_TTL_S = 8.0
RECENT_DEALS_TTL_S = 45.0
RECENT_DEALS_MAX_SYMBOLS = 5


def _is_order_mutation(method: str, path: str) -> bool:
    return str(method).upper() != "GET" and "order" in str(path).lower()


@dataclass
class BinanceConfig:
    api_key: str = ""
    api_secret: str = ""
    testnet: bool = False
    symbol: str = ""
    leverage: int = 5
    margin_type: str = "ISOLATED"
    paper: bool = False
    min_margin_ratio: float = 0.05
    be_trigger_pips: float = 18.0
    be_offset_pips: float = 12.0
    trail_start_pips: float = 25.0
    trail_step_pips: float = 15.0
    pip_size: float = 0.1


def round_to_step(value: float, step: float) -> float:
    if step <= 0:
        return value
    precision = max(0, int(round(-math.log10(step)))) if step < 1 else 0
    rounded = math.floor(value / step + 1e-9) * step
    return round(rounded, precision)


def round_position_qty(value: float, step: float) -> float:
    """Size for closing a whole live position, which is already an exact multiple of the step.

    round_to_step can floor one step short on a large position, and the dust left on the LONG
    side then blocks the SHORT close. Entry sizing stays on round_to_step.
    """
    if step <= 0:
        return value
    precision = max(0, int(round(-math.log10(step)))) if step < 1 else 0
    units = value / step
    nearest = round(units)
    whole = nearest if abs(units - nearest) <= max(1e-9, abs(units) * 1e-12) else math.floor(units)
    return round(whole * step, precision)


def round_to_tick(price: float, tick: float) -> float:
    return round_to_step(price, tick)


def _is_percent_price_error(err: str | Exception) -> bool:
    msg = str(err or "")
    return "PERCENT_PRICE" in msg or "-4131" in msg or "percent_price" in msg.lower()


def _is_price_bound_error(err: str | Exception) -> bool:
    """Binance -4016: LIMIT price outside the exchange price band for this side."""
    msg = str(err or "").lower()
    return (
        "-4016" in msg
        or "can't be higher" in msg
        or "can't be lower" in msg
        or "cannot be higher" in msg
        or "cannot be lower" in msg
    )


def _clamp_band_price(px: float, *, band_min: float, band_max: float, tick: float) -> float:
    """Round to tick and force the price inside [band_min, band_max]. 0 = unusable."""
    if px <= 0 or band_max <= 0 or band_min > band_max:
        return 0.0
    px = min(max(px, band_min), band_max)
    if tick > 0:
        px = round_to_tick(px, tick)
        if px < band_min:
            px = round_to_tick(band_min + tick, tick)
        if px > band_max:
            px = round_to_tick(band_max, tick)
    if px <= 0 or px < band_min - 1e-12 or px > band_max + 1e-12:
        return 0.0
    return px


def build_limit_ioc_candidates(
    *,
    exit_side: str,
    bid: float,
    ask: float,
    mark: float,
    tick: float,
    multiplier_up: float | None = None,
    multiplier_down: float | None = None,
    mark_centered: bool = False,
) -> tuple[list[float], float, float]:
    """
    Aggressive-but-legal LIMIT IOC prices for a reduce-only close.

    BUY (closing a SHORT) walks up from the ask but never above mark*multiplierUp;
    SELL (closing a LONG) walks down from the bid but never below mark*multiplierDown.
    Returns (candidates, band_min, band_max) with every candidate already tick-rounded
    and clamped into the band.
    """
    side = (exit_side or "").upper()
    up = float(multiplier_up or 0) or DEFAULT_PRICE_BAND_UP
    down = float(multiplier_down or 0) or DEFAULT_PRICE_BAND_DOWN
    ref = mark if mark > 0 else (ask if side == "BUY" else bid) or bid or ask
    if ref <= 0:
        return [], 0.0, 0.0
    band_max = ref * up
    band_min = ref * down
    mid = (bid + ask) / 2.0 if bid > 0 and ask > 0 else ref
    if side == "BUY":
        base = ask or mid or ref
        raw = [base, base * 1.001, base * 1.002, base * 1.005, mid, ref * 1.005, ref * 1.01,
               ref * 1.02, ref * 1.03, band_max * 0.999, bid]
        if mark_centered:
            raw = [ref, ref * 1.001, ref * 1.002, ref * 1.005, ref * 1.01, ref * 1.02,
                   ref * 1.03, band_max * 0.999, base, mid]
    else:
        base = bid or mid or ref
        raw = [base, base * 0.999, base * 0.998, base * 0.995, mid, ref * 0.995, ref * 0.99,
               ref * 0.98, ref * 0.97, band_min * 1.001, ask]
        if mark_centered:
            raw = [ref, ref * 0.999, ref * 0.998, ref * 0.995, ref * 0.99, ref * 0.98,
                   ref * 0.97, band_min * 1.001, base, mid]
    out: list[float] = []
    for px in raw:
        c = _clamp_band_price(px, band_min=band_min, band_max=band_max, tick=tick)
        if c > 0 and c not in out:
            out.append(c)
    return out, band_min, band_max


def close_leg_sides(magic: int) -> tuple[str, str] | None:
    """Order side + hedge positionSide needed to close a scanner leg by MAGIC.

    MAGIC_SHORT=88001 is the primary short → BUY back the SHORT side.
    MAGIC_LONG1=88002 / MAGIC_LONG2=88003 are recovery longs → SELL the LONG side.
    Returns None for unknown magics so callers fall back to a full symbol close.
    """
    magic_i = int(magic)
    if magic_i == 88001:
        return "BUY", "SHORT"
    if magic_i in (88002, 88003):
        return "SELL", "LONG"
    return None



def _is_placeholder_deal(d: dict[str, Any]) -> bool:
    """remember_close_deals summary row (ticket = order id / "close-…"), not a real exchange fill."""
    t = str(d.get("ticket") or "")
    o = str(d.get("order_id") or "")
    return (not t) or t.startswith("close-") or (bool(o) and t == o)


def merge_deal_rows(*lists: list[dict[str, Any]] | None, cap: int = 200) -> list[dict[str, Any]]:
    """Union of history rows, newest first, earlier lists win.

    Real fills are unique by trade id, so one order's several fills all stay (a 5-fill
    stop-loss close used to collapse to its smallest piece). A placeholder close row is
    kept only until a real fill of the same order is present.
    """
    rows = [d for lst in lists for d in (lst or []) if isinstance(d, dict)]
    real_orders = {
        str(d.get("order_id") or "") for d in rows if d.get("order_id") and not _is_placeholder_deal(d)
    }
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for d in rows:
        if _is_placeholder_deal(d):
            oid = str(d.get("order_id") or "")
            if oid and oid in real_orders:
                continue
            key = "o:" + (oid or str(d.get("ticket") or ""))
        else:
            key = "t:" + str(d.get("ticket"))
        if key in seen:
            continue
        seen.add(key)
        out.append(d)
    out.sort(key=lambda d: int(d.get("time") or 0), reverse=True)
    return out[:cap]

class BinanceConnector:
    """Signed REST client for Binance USD-M Futures."""

    def __init__(self, cfg: BinanceConfig | None = None):
        self.cfg = cfg or BinanceConfig()
        self._symbol_info: dict[str, Any] | None = None
        self._connected = False
        self._time_offset_ms = 0
        self._time_synced_at = 0.0
        self._hedge_mode: bool | None = None
        self._all_specs_cache: dict[str, dict[str, Any]] = {}
        self._all_specs_loaded_at = 0.0
        self._prepared_cache: dict[tuple[str, int, str], float] = {}
        self._leverage_fail_cache: dict[tuple[str, str], float] = {}
        self._http_conn: http.client.HTTPSConnection | None = None
        self._http_host: str = ""
        self._positions_cache: list[dict[str, Any]] | None = None
        self._positions_cache_ts = 0.0
        self._positions_cache_ttl = 1.5
        # Survives TTL invalidation — UI must not flicker FLAT during REST cool.
        self._last_good_positions: list[dict[str, Any]] = []
        self._last_good_positions_ts = 0.0
        self._last_good_account: dict[str, Any] | None = None
        self._last_good_account_ts = 0.0
        self._last_good_deals: list[dict[str, Any]] = []
        self._last_good_deals_ts = 0.0
        self._last_good_calendar: dict[str, Any] | None = None
        self._last_good_calendar_ts = 0.0
        self._history_cache_hydrated = False
        # Symbols recently traded/closed — survives flatten so /api/logs still queries them.
        self._deal_symbol_history: set[str] = set()
        self._recent_deals_cache: dict[str, Any] | None = None
        self._hydrate_history_cache_from_disk()
        # Fail-fast cool-down after 418/429 — never time.sleep(60+) on the request path
        # (that froze /health + WS accept under threadpool saturation).
        self._rest_cool_until = 0.0
        self._rest_cool_reason = ""
        self._weight_cool_until = 0.0
        self._weight_hot_minute = -1
        self._used_weight_1m = 0.0
        self._used_weight_minute = -1
        self._local_weight = 0.0
        self._local_weight_minute = -1
        self._weight_depth = 0
        self._weight_reserved_for_call = False
        self._weight_budget_lock = threading.Lock()
        # Binance 418 = IP ban. Any request during the ban extends it, so this is never
        # bypassed (not even by closes) and never cleared by login/close-cool paths.
        self._rest_ban_until = 0.0
        self._rest_ban_host = self._http_host_name()
        self._rest_ban_strikes = 0
        self._load_persisted_ban()
        # Optional WS/book provider (wired from tick_stream) — Sep quiet REST rein.
        self._tick_provider: Any = None
        self._book_ticker_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._mark_price_cache: dict[str, tuple[float, float]] = {}
        if self.cfg.api_key and self.cfg.api_secret and not self.cfg.paper:
            self._connected = True
            self.sync_server_time(force=True)

    def set_tick_provider(self, provider: Any) -> None:
        """Inject WS tick lookup: provider(symbol) -> {bid,ask,...} | None."""
        self._tick_provider = provider

    @property
    def base_url(self) -> str:
        return TESTNET if self.cfg.testnet else MAINNET

    def configure(self, api_key: str, api_secret: str, testnet: bool | None = None) -> None:
        new_key = (api_key or "").strip()
        new_secret = (api_secret or "").strip()
        new_testnet = self.cfg.testnet if testnet is None else testnet
        same_creds = (
            self.cfg.api_key == new_key
            and self.cfg.api_secret == new_secret
            and self.cfg.testnet == new_testnet
            and self._time_synced_at
            and time.time() - self._time_synced_at < 300
        )
        self.cfg.api_key = new_key
        self.cfg.api_secret = new_secret
        if testnet is not None:
            self.cfg.testnet = testnet
        if not same_creds:
            self._symbol_info = None
            self._all_specs_cache = {}
            self._all_specs_loaded_at = 0.0
            self._prepared_cache = {}
            self._close_http()
        self._connected = bool(self.cfg.api_key and self.cfg.api_secret) or self.cfg.paper
        if self.cfg.api_key and self.cfg.api_secret and not self.cfg.paper and not same_creds:
            self.sync_server_time(force=True)

    def sync_server_time(self, force: bool = False) -> None:
        if not force and self._time_synced_at and time.time() - self._time_synced_at < 300:
            return
        try:
            data = self._request("GET", "/fapi/v1/time", signed=False)
            server_ms = int(data.get("serverTime", 0))
            local_ms = int(time.time() * 1000)
            self._time_offset_ms = server_ms - local_ms
            self._time_synced_at = time.time()
            log.info("Binance time sync offset_ms=%s", self._time_offset_ms)
        except Exception as e:
            log.warning("Binance time sync failed: %s", e)

    def _server_timestamp_ms(self) -> int:
        if not self._time_synced_at:
            self.sync_server_time(force=True)
        return int(time.time() * 1000) + self._time_offset_ms

    def _headers(self, signed: bool = False) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if signed and self.cfg.api_key:
            h["X-MBX-APIKEY"] = self.cfg.api_key
        return h

    def _close_http(self) -> None:
        if self._http_conn is not None:
            try:
                self._http_conn.close()
            except Exception:
                pass
        self._http_conn = None
        self._http_host = ""

    def rest_cooling_left(self) -> float:
        return max(0.0, self._rest_cool_until - time.monotonic(), self.rest_ban_left())

    def rest_ban_left(self) -> float:
        """418 ban is wall-clock and per host (testnet ban never blocks mainnet)."""
        left = getattr(self, "_rest_ban_until", 0.0) - time.time()
        if left <= 0:
            return 0.0
        if getattr(self, "_rest_ban_host", self._http_host_name()) != self._http_host_name():
            return 0.0
        return left

    def _load_persisted_ban(self) -> None:
        path = (os.environ.get("REST_BAN_FILE") or "").strip()
        if not path:
            return
        try:
            data = json.loads(open(path, encoding="utf-8").read())
            until = float(data.get("until_epoch") or 0.0)
            if until > time.time():
                self._rest_ban_until = until
                self._rest_ban_host = str(data.get("host") or "")
                self._rest_cool_reason = "418"
                log.error(
                    "Binance 418 ban restored from disk host=%s %.0fs left",
                    self._rest_ban_host,
                    until - time.time(),
                )
        except FileNotFoundError:
            return
        except Exception as e:  # noqa: BLE001
            log.warning("rest ban file %s: %s", path, e)

    def _persist_ban(self) -> None:
        path = (os.environ.get("REST_BAN_FILE") or "").strip()
        if not path:
            return
        try:
            from execution_guard import atomic_write_json

            atomic_write_json(path, {"until_epoch": self._rest_ban_until, "host": self._rest_ban_host})
        except Exception as e:  # noqa: BLE001
            log.warning("rest ban persist %s: %s", path, e)

    def clear_rest_cool(self) -> None:
        """Allow an explicit login/retry to probe Binance again (429 cool only, never a 418 ban)."""
        self._rest_cool_until = 0.0
        if self.rest_ban_left() <= 0:
            self._rest_cool_reason = ""

    def _raise_if_rest_cooling(self) -> None:
        ban = self.rest_ban_left()
        if ban > 0:
            raise RuntimeError(f"Binance REST cooling (418) {ban:.0f}s left")
        left = self.rest_cooling_left()
        if left > 0:
            raise RuntimeError(
                f"Binance REST cooling ({self._rest_cool_reason or 'rate'}) {left:.0f}s left"
            )

    def _raise_if_banned(self) -> None:
        ban = self.rest_ban_left()
        if ban > 0:
            raise RuntimeError(f"Binance REST cooling (418) {ban:.0f}s left")

    def _engage_rest_ban(self, retry_after_s: float | None) -> None:
        """418 IP ban: honor Retry-After in full (retrying early extends it); else escalate 60s → 900s."""
        self._rest_ban_strikes = getattr(self, "_rest_ban_strikes", 0) + 1
        if retry_after_s and retry_after_s > 0:
            seconds = float(retry_after_s)
        else:
            seconds = min(900.0, 60.0 * (2 ** (self._rest_ban_strikes - 1)))
        seconds = max(30.0, min(seconds, 3 * 86400.0))
        until = time.time() + seconds
        host = self._http_host_name()
        if getattr(self, "_rest_ban_host", host) != host or until > getattr(self, "_rest_ban_until", 0.0):
            self._rest_ban_until = until
            self._rest_ban_host = host
            self._rest_cool_reason = "418"
            self._persist_ban()
            log.error(
                "Binance 418 IP ban — all REST paused %.0fs (strike %s, retry_after=%s)",
                seconds,
                self._rest_ban_strikes,
                retry_after_s,
            )

    def _rest_ban_result(self, symbol: str) -> dict[str, Any]:
        left = self.rest_ban_left()
        log.error("close %s deferred: Binance 418 IP ban %.0fs left (sending would extend it)", symbol or "ALL", left)
        return {
            "ok": False,
            "error": "rest_ip_ban",
            "detail": f"Binance 418 IP ban — {left:.0f}s left; close retries after ban",
            "retry_in_s": round(left, 1),
            "symbol": symbol,
        }

    def _trading_host(self) -> str:
        return str(urllib.parse.urlparse(self.base_url).hostname or "").lower()

    def _note_rest_success(
        self,
        used_weight: Any = None,
        *,
        signed: bool = False,
        host: str | None = None,
        path: str | None = None,
    ) -> None:
        if getattr(self, "_rest_ban_strikes", 0) and self.rest_ban_left() <= 0:
            self._rest_ban_strikes = 0
        # Mainnet public klines (history) must not drive the testnet desk weight pause.
        trade_host = self._trading_host()
        req_host = str(host or trade_host or "").lower()
        if trade_host and req_host and req_host != trade_host:
            return
        w = _float_or_none(used_weight)
        if w is None:
            return
        minute = int(time.time() // 60)
        prev = float(getattr(self, "_used_weight_1m", 0.0) or 0.0)
        if (
            int(getattr(self, "_used_weight_minute", -1)) == minute
            and w - prev >= 300
            and not self._header_weight_unreliable()
        ):
            # Testnet bills some reads 100x the docs — name the call so it can be removed.
            log.warning("WEIGHT_JUMP +%.0f (%.0f→%.0f) after %s", w - prev, prev, w,
                        path or getattr(self, "_last_rest_path", "?"))
        if self._header_weight_unreliable():
            # Measured Dec 16: on testnet, balance / openOrders / openAlgoOrders / positionRisk return
            # a counter that is not ours (877-1830 while /time, read either side, said 60-140). It climbs
            # through the minute and can pass the limit, so no testnet header may start a pause, however
            # high. The local tally and real 429/418 replies drive it instead.
            self._testnet_header_weight = w
            return
        self._used_weight_1m = w
        self._used_weight_minute = minute
        self._local_weight = max(float(getattr(self, "_local_weight", 0.0) or 0.0), w)
        self._local_weight_minute = minute
        # Binance futures IP limit is 2400/min. Pause discretionary traffic before 429 → 418.
        if w >= REST_WEIGHT_SOFT_LIMIT:
            self._weight_hot_minute = minute
            secs = max(1.0, 60.0 - (time.time() % 60.0))
            # A reading already at/over the hard cap means this minute stampeded.
            # Spill into the next minute so the retry herd cannot restart at :00.
            if w >= REST_WEIGHT_HARD_LIMIT:
                secs += 25.0
            # Testnet full-book blowouts stay in the rolling 60s window — hold ≥75s so
            # the next reconcile cannot re-arm HARD every minute into a 418.
            if w >= REST_WEIGHT_SOFT_LIMIT and not self._header_weight_unreliable():
                secs = max(secs, 75.0)
            until = time.monotonic() + secs
            if until > getattr(self, "_weight_cool_until", 0.0):
                self._weight_cool_until = until
                log.warning(
                    "Binance used weight %.0f/2400 — market-data REST paused %.0fs top=%s",
                    w,
                    secs,
                    self._top_paths(),
                )
            if w >= REST_WEIGHT_HARD_LIMIT:
                # Do NOT engage full REST cool here — that blocked signed reads, then stampeded
                # force positionRisk/userTrades the instant cool ended (idle → 418 loop).
                # Soft/hard both use _weight_cool_until; signed GETs pause, mutations/closes pass.
                log.warning(
                    "Binance used weight %.0f/2400 HARD — signed GETs paused %.0fs (no rest-cool stampede)",
                    w,
                    secs,
                )

    def _header_weight_unreliable(self) -> bool:
        if os.environ.get("TESTNET_TRUST_WEIGHT_HEADER", "0") == "1":
            return False
        return bool(getattr(self.cfg, "testnet", False))

    def _weight_pause_left(self) -> float:
        """Seconds left in weight pause — cool timer OR remainder of the hot UTC minute."""
        left = getattr(self, "_weight_cool_until", 0.0) - time.monotonic()
        minute = int(time.time() // 60)
        if (
            float(getattr(self, "_used_weight_1m", 0.0) or 0.0) >= REST_WEIGHT_SOFT_LIMIT
            and int(getattr(self, "_weight_hot_minute", -1)) == minute
        ):
            # Cool timer can expire a hair early; keep pausing until the Binance minute rolls.
            left = max(left, max(0.2, 60.0 - (time.time() % 60.0)))
        return max(0.0, left)

    def _count_path(self, path: str) -> None:
        minute = int(time.time() // 60)
        if getattr(self, "_path_minute", None) != minute:
            self._path_minute = minute
            self._path_counts = {}
        counts = self._path_counts
        counts[path] = counts.get(path, 0) + 1

    def _top_paths(self) -> list[tuple[str, int]]:
        counts = getattr(self, "_path_counts", None) or {}
        return sorted(counts.items(), key=lambda kv: kv[1], reverse=True)[:6]

    def _estimate_request_weight(self, method: str, path: str, params: dict[str, Any] | None) -> float:
        """Local budget so a burst cannot jump 1600 → 5800 before Binance's header comes back."""
        p = str(path or "")
        has_symbol = bool((params or {}).get("symbol"))
        if "positionRisk" in p:
            return 5.0 if has_symbol else FULL_BOOK_EST_WEIGHT
        if "bookTicker" in p:
            return 2.0 if has_symbol else 5.0
        if "klines" in p:
            return 10.0
        if "ticker/24hr" in p or "ticker/24h" in p:
            return 1.0 if has_symbol else 40.0
        if "premiumIndex" in p:
            return 1.0 if has_symbol else 10.0
        if "exchangeInfo" in p:
            return 40.0
        if p.endswith("/account") or p.endswith("/fapi/v2/account"):
            # Official weight 5; testnet headers show multi-k — reserve aggressively.
            return FULL_BOOK_EST_WEIGHT if bool(getattr(self.cfg, "testnet", False)) else 5.0
        if str(method).upper() != "GET":
            return 1.0
        return 5.0

    def _reserve_local_weight(self, method: str, path: str, params: dict[str, Any] | None) -> float:
        self._last_rest_path = f"{method} {path}"
        est = self._estimate_request_weight(method, path, params)
        lock = getattr(self, "_weight_budget_lock", None)
        if lock is None:
            lock = self._weight_budget_lock = threading.Lock()
        with lock:
            minute = int(time.time() // 60)
            if int(getattr(self, "_local_weight_minute", -1)) != minute:
                self._local_weight_minute = minute
                self._local_weight = 0.0
            reported = 0.0
            if int(getattr(self, "_used_weight_minute", -1)) == minute:
                reported = float(self._used_weight_1m or 0.0)
            self._local_weight = max(float(self._local_weight or 0.0), reported) + est
            projected = float(self._local_weight)
            if projected >= REST_WEIGHT_SOFT_LIMIT:
                secs = max(1.0, 60.0 - (time.time() % 60.0))
                if projected >= REST_WEIGHT_HARD_LIMIT:
                    secs += 25.0
                until = time.monotonic() + secs
                if until > getattr(self, "_weight_cool_until", 0.0):
                    self._weight_cool_until = until
                self._weight_hot_minute = minute
                if projected > reported:
                    self._used_weight_1m = projected
                    self._used_weight_minute = minute
            return projected

    # Frames that are already closing. A symbol book read (weight 5) may pass
    # a weight pause from here. Bypass alone does not — SHORT_GONE confirms stay paused.
    _CLOSE_READ_FRAMES = frozenset(
        {
            "close_position",
            "close_by_position_side",
            "close_all_positions",
            "_close_all",
            "_close_one",
            "_position_side_qty",
            "api_close",
            "api_close_all",
            "_ensure_short_tp_orders",
        }
    )

    @contextlib.contextmanager
    def closing_book(self):
        """Mark an in-progress close so its symbol book read can pass a weight pause."""
        self._close_read_depth = int(getattr(self, "_close_read_depth", 0) or 0) + 1
        try:
            yield
        finally:
            self._close_read_depth = max(0, int(self._close_read_depth) - 1)

    def _in_close_path(self) -> bool:
        if int(getattr(self, "_close_read_depth", 0) or 0) > 0:
            return True
        frame = sys._getframe(1)
        for _ in range(16):
            if frame is None:
                return False
            if frame.f_code.co_name in self._CLOSE_READ_FRAMES:
                return True
            frame = frame.f_back
        return False

    def _raise_if_weight_cooling(
        self,
        signed: bool,
        *,
        method: str = "GET",
        path: str = "",
        params: dict[str, Any] | None = None,
        bypass_rest_cool: bool = False,
    ) -> None:
        direct = int(getattr(self, "_weight_depth", 0) or 0) == 0
        if not getattr(self, "_weight_reserved_for_call", False):
            self._weight_reserved_for_call = True
            self._reserve_local_weight(method, path, params)
        try:
            is_get = str(method).upper() == "GET"
            # Orders (POST/DELETE) still go out so a naked 10x can flatten.
            # Discretionary GETs stop once this process has reserved the soft
            # budget. bypass_rest_cool does not open that door (SHORT_GONE
            # confirms stay paused). A close already in progress may read one
            # symbol's book. A 418 is handled separately and is never bypassed.
            if not is_get:
                return
            close_symbol = str((params or {}).get("symbol") or "").strip()
            close_path = str(path or "")
            # Flatten must proceed through a weight pause: one-symbol book, account book,
            # and the close-order lookup. Full-book positionRisk stays blocked.
            if self._in_close_path():
                if close_path.endswith("/account"):
                    return
                if close_path == "/fapi/v1/order" and close_symbol:
                    return
                if "positionRisk" in close_path and close_symbol:
                    return
                if close_symbol and close_path in ("/fapi/v1/openOrders", "/fapi/v1/openAlgoOrders"):
                    return
                # Lot size + hedge mode are needed to build the close order. After a restart neither
                # is cached yet, so a pause here refused the user's close before it was ever sent.
                if close_path in ("/fapi/v1/exchangeInfo", "/fapi/v1/positionSide/dual"):
                    return
            left = self._weight_pause_left()
            projected = float(getattr(self, "_local_weight", 0.0) or 0.0)
            if left <= 0 and projected < REST_WEIGHT_SOFT_LIMIT:
                return
            raise RuntimeError(
                f"Binance REST cooling (weight) {max(left, 1.0):.0f}s left"
            )
        finally:
            if direct:
                self._weight_reserved_for_call = False

    def used_weight_1m(self) -> float:
        """Weight used in the current UTC minute; a reading from an earlier minute counts as 0.

        Testnet's false 2000+ headers are stored, but its normal ones are not, so a stored reading
        was never replaced: every "used >= 800" gate stayed shut and the 24h stats froze for hours.
        """
        if int(getattr(self, "_used_weight_minute", -1)) != int(time.time() // 60):
            return 0.0
        return float(getattr(self, "_used_weight_1m", 0.0) or 0.0)

    def _wait_or_clear_cool_for_close(self, *, max_wait_s: float = 12.0) -> float:
        """Frozen close cool path (Sep 23–25 normal): wait briefly, then clear residual and try.

        Do not set max_wait_s=0 by default — instant clear hammered Binance and starved entries.
        Locked by frozen_strategy.CLOSE_REST_COOL_MAX_WAIT_S.
        """
        # Hard floor: never re-enter the instant-clear path even if a caller passes 0.
        try:
            max_wait_s = float(max_wait_s)
        except (TypeError, ValueError):
            max_wait_s = 12.0
        if max_wait_s <= 0:
            log.warning("close: ignoring max_wait_s=%s — forced to 12s (Sep23-25 lock)", max_wait_s)
            max_wait_s = 12.0
        if self.rest_ban_left() > 0:
            # Sending during a 418 ban extends it — never clear it; callers return rest_ip_ban.
            return 0.0
        left = self.rest_cooling_left()
        if left <= 0:
            return 0.0
        wait = min(left + 0.2, max(0.0, float(max_wait_s)))
        if wait <= 0:
            log.warning(
                "close: clearing REST cool %.1fs (%s) with no wait",
                left,
                self._rest_cool_reason or "rate",
            )
            self.clear_rest_cool()
            return 0.0
        log.warning(
            "close: REST cool %.1fs (%s) — waiting %.1fs then attempting",
            left,
            self._rest_cool_reason or "rate",
            wait,
        )
        time.sleep(wait)
        still = self.rest_cooling_left()
        if still > 0:
            log.warning("close: clearing residual cool %.1fs for emergency order", still)
            self.clear_rest_cool()
        return wait

    def _engage_rest_cool(self, reason: str, seconds: float) -> None:
        """Record cool-down without sleeping — callers fail immediately."""
        # Keep cool short so Settings → Retry Connect recovers quickly.
        seconds = max(1.0, min(float(seconds), 25.0))
        until = time.monotonic() + seconds
        if until > self._rest_cool_until:
            self._rest_cool_until = until
            self._rest_cool_reason = reason
            log.error("Binance %s — cool %.0fs (fail-fast, no thread sleep)", reason, seconds)

    def cached_positions(self) -> list[dict[str, Any]]:
        """Non-blocking snapshot for /health and gates — never hits Binance."""
        if self._positions_cache is not None:
            return list(self._positions_cache)
        return list(self._last_good_positions)

    def last_good_positions(self) -> list[dict[str, Any]]:
        return list(self._last_good_positions)

    def _http_host_name(self) -> str:
        return urllib.parse.urlparse(self.base_url).netloc

    def _request_keepalive(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        signed: bool = False,
        timeout: float = 10.0,
        *,
        bypass_rest_cool: bool = False,
    ) -> Any:
        """Signed/unsigned REST via persistent HTTPS connection (order hot path)."""
        params = dict(params or {})
        host = self._http_host_name()
        # Binance drops idle keep-alive sockets server-side. Reusing one made the next order die
        # with "Remote end closed connection without response" (outcome unknown → entry lost,
        # exit delayed). Open a fresh socket when this one sat idle.
        idle_s = time.time() - float(getattr(self, "_http_last_used", 0.0) or 0.0)
        if self._http_conn is not None and idle_s > HTTP_KEEPALIVE_IDLE_S:
            self._close_http()
        if self._http_conn is None or self._http_host != host:
            self._close_http()
            ctx = ssl.create_default_context()
            self._http_conn = http.client.HTTPSConnection(host, timeout=timeout, context=ctx)
            self._http_host = host

        if signed:
            params["timestamp"] = self._server_timestamp_ms()
            params["recvWindow"] = 60000
            query = urllib.parse.urlencode(params)
            sig = hmac.new(
                self.cfg.api_secret.encode("utf-8"),
                query.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            req_path = f"{path}?{query}&signature={sig}"
        else:
            qs = urllib.parse.urlencode(params) if params else ""
            req_path = f"{path}" + (f"?{qs}" if qs else "")

        headers = self._headers(signed)
        mutating = _is_order_mutation(method, path)
        self._weight_depth = int(getattr(self, "_weight_depth", 0) or 0) + 1
        try:
            self._raise_if_banned()
            self._raise_if_weight_cooling(
                signed, method=method, path=path, params=params, bypass_rest_cool=bypass_rest_cool
            )
            if not bypass_rest_cool:
                self._raise_if_rest_cooling()
            if mutating:
                self._invalidate_fresh_book()
            self._count_path(path)
            self._http_conn.request(method, req_path, headers=headers)
            resp = self._http_conn.getresponse()
            body = resp.read().decode("utf-8", errors="replace")
            self._http_last_used = time.time()
            if resp.status >= 400:
                try:
                    detail = json.loads(body)
                except json.JSONDecodeError:
                    detail = {"msg": body}
                msg = detail.get("msg") or detail.get("detail") or body
                code = detail.get("code")
                retry_after = _retry_after_seconds(resp.getheader("Retry-After"))
                if resp.status == 418:
                    self._engage_rest_ban(retry_after)
                elif resp.status == 429:
                    self._engage_rest_cool("429", min(max(retry_after or 10.0, 1.0), 60.0))
                raise RuntimeError(f"{msg} (code={code}, http={resp.status})")
            self._note_rest_success(
                resp.getheader("X-MBX-USED-WEIGHT-1M"),
                signed=signed,
                host=host,
                path=path,
            )
            return json.loads(body) if body else {}
        except Exception:
            self._close_http()
            raise
        finally:
            self._weight_depth = max(0, int(getattr(self, "_weight_depth", 1) or 1) - 1)
            if self._weight_depth == 0:
                self._weight_reserved_for_call = False
            if mutating:
                self._invalidate_fresh_book()

    def _foreign_rest_host(self, base_url: str | None) -> bool:
        """True when the request host is not the live trading host (e.g. mainnet klines on testnet desk)."""
        if not base_url:
            return False
        req = str(urllib.parse.urlparse(base_url).hostname or "").lower()
        trade = self._trading_host()
        return bool(req and trade and req != trade)

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        signed: bool = False,
        timeout: float = 10.0,
        base_url: str | None = None,
        *,
        bypass_rest_cool: bool = False,
    ) -> Any:
        self._weight_depth = int(getattr(self, "_weight_depth", 0) or 0) + 1
        foreign = self._foreign_rest_host(base_url)
        try:
            self._raise_if_banned()
            # Foreign-host public history must not reserve or trip the trading-host pause.
            if not foreign:
                self._raise_if_weight_cooling(
                    signed, method=method, path=path, params=params, bypass_rest_cool=bypass_rest_cool
                )
                if not bypass_rest_cool:
                    self._raise_if_rest_cooling()
            if _is_order_mutation(method, path):
                self._invalidate_fresh_book()
                try:
                    return self._request_once(
                        method, path, params, signed, timeout, base_url, bypass_rest_cool=bypass_rest_cool
                    )
                finally:
                    self._invalidate_fresh_book()
            return self._request_once(method, path, params, signed, timeout, base_url, bypass_rest_cool=bypass_rest_cool)
        finally:
            self._weight_depth = max(0, int(getattr(self, "_weight_depth", 1) or 1) - 1)
            if self._weight_depth == 0:
                self._weight_reserved_for_call = False

    def _request_once(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None,
        signed: bool,
        timeout: float,
        base_url: str | None,
        *,
        bypass_rest_cool: bool,
    ) -> Any:
        params = dict(params or {})
        root = (base_url or self.base_url).rstrip("/")
        last_err: Exception | None = None
        for attempt in range(5):
            if signed:
                params["timestamp"] = self._server_timestamp_ms()
                params["recvWindow"] = 60000
                query = urllib.parse.urlencode(params)
                sig = hmac.new(
                    self.cfg.api_secret.encode("utf-8"),
                    query.encode("utf-8"),
                    hashlib.sha256,
                ).hexdigest()
                url = f"{root}{path}?{query}&signature={sig}"
            else:
                qs = urllib.parse.urlencode(params) if params else ""
                url = f"{root}{path}" + (f"?{qs}" if qs else "")

            req = urllib.request.Request(url, method=method, headers=self._headers(signed))
            self._count_path(path)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    out = json.loads(resp.read().decode("utf-8"))
                    self._note_rest_success(
                        resp.headers.get("X-MBX-USED-WEIGHT-1M"),
                        signed=signed,
                        host=urllib.parse.urlparse(root).hostname,
                        path=path,
                    )
                    return out
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", errors="replace")
                try:
                    detail = json.loads(body)
                except json.JSONDecodeError:
                    detail = {"msg": body}
                msg = detail.get("msg") or detail.get("detail") or body
                if signed and attempt < 2 and ("Timestamp" in str(msg) or "-1021" in str(body)):
                    self.sync_server_time(force=True)
                    last_err = RuntimeError(msg)
                    continue
                retry_after = _retry_after_seconds(e.headers.get("Retry-After") if e.headers else None)
                if e.code == 429:
                    self._engage_rest_cool("429", min(max(retry_after or 1.0, 0.5), 60.0))
                    raise RuntimeError(detail.get("msg") or detail.get("detail") or body) from e
                if e.code == 418:
                    # Do NOT sleep here — sleeping blocked the whole bridge for minutes.
                    self._engage_rest_ban(retry_after)
                    raise RuntimeError("IP banned by Binance (418) — reduce request rate") from e
                raise RuntimeError(detail.get("msg") or detail.get("detail") or body) from e
            except urllib.error.URLError as e:
                last_err = e
                if attempt < 4:
                    time.sleep(min(0.35 * (attempt + 1), 1.2))
                    continue
                raise RuntimeError(str(e)) from e
        if last_err:
            raise RuntimeError(str(last_err))
        raise RuntimeError("request failed")

    def ping(self) -> bool:
        try:
            self._request("GET", "/fapi/v1/ping")
            return True
        except Exception:
            return False

    def exchange_info(self, force: bool = False) -> dict[str, Any]:
        if self._symbol_info and not force:
            return self._symbol_info
        data = self._request("GET", "/fapi/v1/exchangeInfo")
        sym = self.cfg.symbol.upper()
        for s in data.get("symbols", []):
            if s.get("symbol") == sym:
                self._symbol_info = self._parse_symbol_filters(s)
                return self._symbol_info
        raise RuntimeError(f"Symbol {sym} not found on Binance Futures")

    def _parse_symbol_filters(self, s: dict[str, Any]) -> dict[str, Any]:
        sym = str(s.get("symbol", "")).upper()
        filters = {f["filterType"]: f for f in s.get("filters", [])}
        lot = filters.get("LOT_SIZE", {})
        market_lot = filters.get("MARKET_LOT_SIZE", {}) or {}
        price_f = filters.get("PRICE_FILTER", {})
        min_notional_f = filters.get("MIN_NOTIONAL") or filters.get("NOTIONAL", {})
        min_notional = float(min_notional_f.get("notional", min_notional_f.get("minNotional", "5")))
        pct_f = filters.get("PERCENT_PRICE") or {}
        pct_side_f = filters.get("PERCENT_PRICE_BY_SIDE") or {}
        mult_up = _float_or_none(pct_f.get("multiplierUp") or pct_side_f.get("askMultiplierUp"))
        mult_down = _float_or_none(pct_f.get("multiplierDown") or pct_side_f.get("bidMultiplierDown"))
        lot_max = float(lot.get("maxQty", "1000"))
        # Market orders are capped by MARKET_LOT_SIZE — ignoring it yields -4005.
        market_max_raw = market_lot.get("maxQty")
        market_max = float(market_max_raw) if market_max_raw not in (None, "") else lot_max
        if market_max <= 0:
            market_max = lot_max
        market_step = float(market_lot.get("stepSize") or lot.get("stepSize", "0.001"))
        market_min = float(market_lot.get("minQty") or lot.get("minQty", "0.001"))
        return {
            "symbol": sym,
            "status": s.get("status"),
            "pricePrecision": s.get("pricePrecision", 2),
            "quantityPrecision": s.get("quantityPrecision", 3),
            "tickSize": float(price_f.get("tickSize", "0.01")),
            "stepSize": float(lot.get("stepSize", "0.001")),
            "minQty": float(lot.get("minQty", "0.001")),
            "maxQty": lot_max,
            "marketMaxQty": market_max,
            "marketMinQty": market_min,
            "marketStepSize": market_step,
            "minNotional": min_notional,
            "multiplierUp": mult_up,
            "multiplierDown": mult_down,
            "contractType": s.get("contractType"),
        }

    def load_all_symbol_specs(self, force: bool = False) -> dict[str, dict[str, Any]]:
        if self._all_specs_cache and not force and time.time() - self._all_specs_loaded_at < 3600:
            return self._all_specs_cache
        # Never refresh exchangeInfo during cool/weight pause — serve cache or fail.
        if self.rest_cooling_left() > 0.25 or self._weight_pause_left() > 0.05:
            if self._all_specs_cache:
                return self._all_specs_cache
            if self.rest_cooling_left() > 0.25:
                self._raise_if_rest_cooling()
            if not self._in_close_path():
                raise RuntimeError(
                    f"Binance REST cooling (weight) {self._weight_pause_left():.0f}s left"
                )
        data = self._request("GET", "/fapi/v1/exchangeInfo", timeout=45.0)
        cache: dict[str, dict[str, Any]] = {}
        for s in data.get("symbols", []):
            if s.get("status") != "TRADING":
                continue
            parsed = self._parse_symbol_filters(s)
            cache[parsed["symbol"]] = parsed
        self._all_specs_cache = cache
        self._all_specs_loaded_at = time.time()
        log.info("Cached %s Binance Futures symbol specs", len(cache))
        return cache

    def get_symbol_spec(self, symbol: str) -> dict[str, Any]:
        sym = symbol.upper()
        if self._all_specs_cache and sym in self._all_specs_cache:
            return dict(self._all_specs_cache[sym])
        cache = self.load_all_symbol_specs()
        if sym not in cache:
            raise RuntimeError(f"Symbol {sym} not found on Binance Futures")
        return dict(cache[sym])

    def remember_close_deals(self, closed_legs: list[dict[str, Any]] | None) -> None:
        """Prepend manual/auto close fills into sticky history so UI updates immediately."""
        if not closed_legs:
            return
        now_ms = int(time.time() * 1000)
        rows: list[dict[str, Any]] = []
        for leg in closed_legs:
            if not isinstance(leg, dict):
                continue
            sym = str(leg.get("symbol") or "").upper()
            if not sym:
                continue
            self._deal_symbol_history.add(sym)
            pos_side = str(leg.get("position_side") or leg.get("side") or "").upper()
            # Closing SHORT = BUY cover; closing LONG = SELL.
            exit_type = "BUY" if pos_side in ("SHORT", "SELL") else "SELL"
            vol = float(leg.get("volume") or 0)
            px = float(leg.get("fill_price") or leg.get("price") or 0)
            rpnl = float(leg.get("realized_pnl") if leg.get("realized_pnl") is not None else leg.get("profit") or 0)
            rows.append(
                {
                    "ticket": leg.get("order") or f"close-{sym}-{now_ms}",
                    "order_id": leg.get("order"),
                    "symbol": sym,
                    "type": exit_type,
                    "volume": vol,
                    "price": px,
                    "quote_qty": vol * px,
                    "profit": rpnl,
                    "realized_pnl": rpnl,
                    "commission": float(leg.get("commission") or 0),
                    "position_side": pos_side,
                    "time": now_ms,
                    "is_close": True,
                }
            )
        if not rows:
            return
        self._last_good_deals = merge_deal_rows(rows, self._last_good_deals)
        self._last_good_deals_ts = time.time()
        self._persist_history_cache()

    def _hydrate_history_cache_from_disk(self) -> None:
        if self._history_cache_hydrated:
            return
        self._history_cache_hydrated = True
        try:
            from history_cache import load_history_cache

            cached = load_history_cache()
        except Exception as e:
            log.debug("history cache hydrate skipped: %s", e)
            return
        cal = cached.get("calendar")
        if isinstance(cal, dict) and cal.get("days"):
            from calendar_pnl import merge_calendar_day_lists

            prev_days = (self._last_good_calendar or {}).get("days") or []
            merged_days = merge_calendar_day_lists(prev_days, cal.get("days") or [], fresh_wins=False)
            base = dict(self._last_good_calendar or cal)
            base["days"] = merged_days
            base["total_pnl"] = round(sum(float(d.get("pnl") or 0) for d in merged_days), 2)
            base["ok"] = True
            self._last_good_calendar = base
            self._last_good_calendar_ts = time.time()
        deals = cached.get("deals")
        if isinstance(deals, list) and deals:
            self._last_good_deals = merge_deal_rows(deals, self._last_good_deals)
            self._last_good_deals_ts = time.time()
        for s in cached.get("deal_symbols") or []:
            u = str(s or "").upper()
            if u:
                self._deal_symbol_history.add(u)

    def _persist_history_cache(self) -> None:
        try:
            from history_cache import save_history_cache

            save_history_cache(
                calendar=self._last_good_calendar,
                deals=self._last_good_deals,
                deal_symbols=sorted(self._deal_symbol_history),
            )
        except Exception as e:
            log.debug("persist history cache: %s", e)

    def income_summary(self, since_ms: int) -> dict[str, Any]:
        """Every Binance income row since since_ms, summed by type — the exchange's own ledger of
        what moved the wallet. Cached 5 min (income is a heavy endpoint)."""
        key = int(since_ms)
        cache = getattr(self, "_income_summary_cache", None) or {}
        hit = cache.get(key)
        if hit and time.time() - hit[0] < float(os.environ.get("INCOME_SUMMARY_TTL_S", "300") or 300):
            return dict(hit[1])
        rows = self._fetch_realized_income_rows(key, income_type="")
        by: dict[str, float] = {}
        n: dict[str, int] = {}
        for r in rows:
            if int(r.get("time") or 0) < key:
                continue
            t = str(r.get("incomeType") or "OTHER")
            by[t] = by.get(t, 0.0) + float(r.get("income") or 0)
            n[t] = n.get(t, 0) + 1
        out = {"ok": True, "since_ms": key, "total": round(sum(by.values()), 8),
               "by_type": {k: round(v, 8) for k, v in by.items()}, "count": n}
        self._income_summary_cache = {key: (time.time(), out)}
        return dict(out)

    def _fetch_realized_income_rows(self, since_ms: int = 0, income_type: str = "REALIZED_PNL") -> list[dict[str, Any]]:
        """Paginate REALIZED_PNL income — calendar must not miss days beyond 1000 legs."""
        # One history read waits out the weight minute instead of returning yesterday's
        # day buckets. A 418 ban is still not poked.
        if self.rest_ban_left() > 0:
            raise RuntimeError(f"Binance REST cooling (418) {self.rest_ban_left():.0f}s left")
        left = self._weight_pause_left()
        if left > 0.05:
            time.sleep(min(left + 0.4, 50.0))
        rows: list[dict[str, Any]] = []
        cursor = max(0, int(since_ms or 0))
        for _ in range(32):
            params: dict[str, Any] = {"limit": 1000}
            if income_type:  # "" = every type (realized, fees, funding, transfers…)
                params["incomeType"] = income_type
            if cursor > 0:
                params["startTime"] = cursor
            batch = self._request(
                "GET",
                "/fapi/v1/income",
                params,
                signed=True,
                bypass_rest_cool=True,
            )
            if not batch:
                break
            rows.extend(batch)
            if len(batch) < 1000:
                break
            last_ts = int(batch[-1].get("time") or 0)
            if last_ts <= 0 or last_ts < cursor:
                break
            cursor = last_ts + 1
        return rows

    def _note_deal_symbols(self, symbols: list[str] | set[str] | None) -> None:
        for s in symbols or []:
            u = str(s or "").upper()
            if u:
                self._deal_symbol_history.add(u)
        # Cap history size — keep most recent additions by rebuilding from sticky deals + set.
        if len(self._deal_symbol_history) > 40:
            keep: set[str] = set()
            for d in self._last_good_deals[:80]:
                u = str(d.get("symbol") or "").upper()
                if u:
                    keep.add(u)
            for u in list(self._deal_symbol_history)[-20:]:
                keep.add(u)
            self._deal_symbol_history = keep

    def _deal_symbols_for_logs(self, symbol: str | None = None) -> list[str]:
        sym_u = symbol.upper() if symbol else ""
        if sym_u:
            self._note_deal_symbols([sym_u])
            return [sym_u]
        ordered: list[str] = []
        seen: set[str] = set()

        def _add(s: str) -> None:
            u = str(s or "").upper()
            if u and u not in seen:
                seen.add(u)
                ordered.append(u)

        # Open legs first (live context), then sticky fills, then history set.
        try:
            for p in self.cached_positions() or []:
                if float(p.get("volume") or 0) > 1e-12:
                    _add(str(p.get("symbol") or ""))
        except Exception:
            pass
        for d in self._last_good_deals[:80]:
            _add(str(d.get("symbol") or ""))
        for u in sorted(self._deal_symbol_history):
            _add(u)
        # Avoid income hammer while cooling / weight pause / already have symbols.
        weight_paused = self._weight_pause_left() > 0.05
        if (
            not weight_paused
            and self.rest_cooling_left() <= 0.25
            and len(ordered) < 2
        ):
            try:
                income = self._request("GET", "/fapi/v1/income", {"limit": 100}, signed=True)
                for row in income or []:
                    _add(str(row.get("symbol") or ""))
            except Exception as e:
                log.debug("income symbols: %s", e)
        if not ordered and self.cfg.symbol:
            _add(self.cfg.symbol)
        # Hard cap — each symbol is a signed userTrades call (idle /api/logs spam → 418).
        capped = ordered[:RECENT_DEALS_MAX_SYMBOLS]
        self._note_deal_symbols(capped)
        return capped

    def recent_deals(self, limit: int = 50, symbol: str | None = None) -> list[dict[str, Any]]:
        """User trades across active/recent symbols — not only cfg.symbol."""
        self._hydrate_history_cache_from_disk()
        if self.cfg.paper:
            from paper_simulator import paper_store

            return paper_store.recent_deals(limit)
        if not self.cfg.api_key:
            return self._sticky_deals(max(1, min(200, int(limit))), symbol)
        lim = max(1, min(200, int(limit)))
        cache_key = f"{(symbol or '').upper()}|{lim}"
        cached = getattr(self, "_recent_deals_cache", None) or {}
        if (
            cached.get("key") == cache_key
            and time.time() - float(cached.get("ts") or 0) < RECENT_DEALS_TTL_S
            and cached.get("deals") is not None
        ):
            return list(cached["deals"][:lim])
        # Skip hammering userTrades while REST/weight cooling — keep last history visible.
        cool_left = self.rest_cooling_left()
        weight_left = self._weight_pause_left()
        if (cool_left > 0.25 or weight_left > 0.05) and self._last_good_deals:
            return self._sticky_deals(lim, symbol)
        if self.used_weight_1m() >= 1500.0 and self._last_good_deals:
            return self._sticky_deals(lim, symbol)
        # After restart during cool, sticky is empty — allow one bypass so history list repopulates.
        bypass_cool = cool_left > 0.25 and not self._last_good_deals
        symbols = self._deal_symbols_for_logs(symbol)
        per_sym = max(15, lim // max(len(symbols), 1) + 10)
        deals: list[dict[str, Any]] = []
        any_ok = False
        for sym in symbols:
            try:
                rows = self._request(
                    "GET",
                    "/fapi/v1/userTrades",
                    {"symbol": sym, "limit": per_sym},
                    signed=True,
                    bypass_rest_cool=bypass_cool,
                )
                any_ok = True
            except Exception as e:
                log.warning("userTrades %s: %s", sym, e)
                continue
            for t in rows or []:
                side = "BUY" if t.get("buyer") else "SELL"
                deals.append(
                    {
                        "ticket": t.get("id"),
                        "order_id": t.get("orderId"),
                        "symbol": t.get("symbol"),
                        "type": side,
                        "volume": float(t.get("qty", 0)),
                        "price": float(t.get("price", 0)),
                        "quote_qty": float(t.get("quoteQty", 0)),
                        "profit": float(t.get("realizedPnl", 0)),
                        "commission": float(t.get("commission", 0)),
                        "position_side": str(t.get("positionSide") or ""),
                        "time": int(t.get("time", 0)),
                    }
                )
        from deal_pnl import normalize_user_trades
        from trade_history import include_trade_time

        deals = normalize_user_trades(deals)
        deals = [d for d in deals if include_trade_time(d.get("time"))]
        # Permanent union with sticky — never drop prior history on partial polls.
        # Permanent union, per fill (see merge_deal_rows). Fresh REST rows win.
        deals = merge_deal_rows(deals, self._last_good_deals, cap=10_000)
        # Keep a deep sticky buffer (beyond UI limit) so older fills are not discarded.
        sticky_cap = max(lim, 200)
        deals_for_sticky = deals[:sticky_cap]
        if symbol:
            su = symbol.upper()
            deals = [d for d in deals if str(d.get("symbol") or "").upper() == su]
        deals = deals[:lim]
        if deals_for_sticky:
            self._note_deal_symbols({str(d.get("symbol") or "").upper() for d in deals_for_sticky})
            self._last_good_deals = list(deals_for_sticky)
            self._last_good_deals_ts = time.time()
            self._recent_deals_cache = {"key": cache_key, "ts": time.time(), "deals": list(deals)}
            self._persist_history_cache()
            return deals
        # Never clear previous history — empty fetch keeps sticky forever.
        sticky = self._sticky_deals(lim, symbol)
        if sticky:
            self._recent_deals_cache = {"key": cache_key, "ts": time.time(), "deals": sticky}
        return sticky

    def is_symbol_prepared(self, symbol: str, leverage: int, margin_type: str = "ISOLATED") -> bool:
        """True when symbol/leverage was prepared recently (skip redundant REST)."""
        from leverage_policy import ALLOWED_LEVERAGES, SHORT_LEVERAGE

        requested = int(leverage or SHORT_LEVERAGE)
        exchange_lev = requested if requested in ALLOWED_LEVERAGES else SHORT_LEVERAGE
        key = (symbol.upper(), int(exchange_lev), "ISOLATED")
        ts = self._prepared_cache.get(key)
        return bool(ts and time.time() - ts < 3600)

    def prepare_symbol_cached(self, symbol: str, leverage: int, margin_type: str = "ISOLATED") -> None:
        sym = symbol.upper()
        mt = "ISOLATED"
        from leverage_policy import ALLOWED_LEVERAGES, SHORT_LEVERAGE

        requested = int(leverage or SHORT_LEVERAGE)
        exchange_lev = requested if requested in ALLOWED_LEVERAGES else SHORT_LEVERAGE
        if requested != exchange_lev:
            log.warning(
                "prepare_symbol_cached %s: requested %sx clamped to %sx",
                sym,
                requested,
                exchange_lev,
            )
        leverage = exchange_lev
        key = (sym, int(leverage), mt)
        if key in self._prepared_cache and time.time() - self._prepared_cache[key] < 3600:
            self.cfg.symbol = sym
            self.cfg.leverage = int(leverage)
            self.cfg.margin_type = mt
            return
        # Cache only a confirmed set. A failed POST cached here let the next leg go out at
        # the old leverage, because every later check trusted the cache.
        if self.prepare_symbol(sym, leverage, mt):
            self._prepared_cache[key] = time.time()

    def _parse_order_error(self, exc: Exception) -> dict[str, Any]:
        msg = str(exc)
        http_m = re.search(r"http=(\d+)", msg)
        code_m = re.search(r"code=(-?\d+)", msg)
        http_code = int(http_m.group(1)) if http_m else None
        binance_code = int(code_m.group(1)) if code_m else None
        low = msg.lower()
        retryable = (
            http_code in (408, 429, 500, 502, 503, 504)
            or binance_code in (-1001, -1003, -1021)
            or "timeout" in low
            or "timed out" in low
            # Connection drops mid-order were marked no_retry → failed LONG1 / missed hedges.
            or "remote end closed" in low
            or "connection reset" in low
            or "connection aborted" in low
            or "broken pipe" in low
            or "temporarily unavailable" in low
        )
        # Binance documents 5xx as "execution status unknown". Anything that is not one of our
        # RuntimeErrors failed after the request left: socket errors, a garbled body.
        outcome_unknown = http_code in (408, 500, 502, 503, 504) or not isinstance(exc, RuntimeError)
        return {
            "error": msg,
            "http_code": http_code,
            "binance_code": binance_code,
            "retryable": retryable or outcome_unknown,
            "outcome_unknown": outcome_unknown,
        }

    def place_market_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        *,
        client_order_id: str,
        reference_price: float | None = None,
        leverage: int = 5,
        leg: str = "",
    ) -> dict[str, Any]:
        """Fast MARKET order — uses cached filters + optional WS reference price."""
        import time as _time

        if _truthy(os.environ.get("FORWARD_DRY_RUN")):
            return {"ok": False, "error": "FORWARD_DRY_RUN", "dry_run": True, "retryable": False}
        sym = symbol.upper()
        side_u = side.upper()
        if self.cfg.paper:
            from paper_simulator import paper_store

            r = paper_store.order_market_leg(sym, side_u, quantity, None, None, 88001)
            return {
                "ok": bool(r.get("ok")),
                "fill_price": r.get("fill_price"),
                "quantity": r.get("volume"),
                "order_id": r.get("order"),
                "error": r.get("error"),
                "retryable": False,
            }
        if not self.cfg.api_key:
            return {"ok": False, "error": "api_key_missing", "retryable": False}

        leg_u = (leg or "").upper()
        # Desk + scanner both need hedge mode (BUY→LONG / SELL→SHORT).
        if not self.cfg.paper:
            ok_hedge, hedge_err = self.ensure_hedge_mode()
            if not ok_hedge:
                return {
                    "ok": False,
                    "error": f"hedge_mode_required: {hedge_err}",
                    "retryable": False,
                }

        info = self.get_symbol_spec(sym)
        price = float(reference_price or 0)
        if price <= 0:
            tick = self.book_ticker(sym)
            if not tick:
                return {"ok": False, "error": f"no tick for {sym}", "retryable": True}
            price = tick["ask"] if side_u == "BUY" else tick["bid"]
        qty = round_to_step(float(quantity), info["stepSize"])
        qty, qty_err = self._validate_order_qty(qty, price, info)
        if qty_err:
            return {"ok": False, "error": qty_err, "retryable": False}

        self.cfg.symbol = sym
        params: dict[str, Any] = {
            "symbol": sym,
            "side": side_u,
            "type": "MARKET",
            "quantity": qty,
            "newClientOrderId": client_order_id[:36],
            # Default ACK returns avgPrice 0, so every leg was booked at the signal tick and
            # TP / hedge / rescue maths ran on a price the order never got.
            "newOrderRespType": "RESULT",
        }
        params.update(self._position_side_param_for_leg(side_u, leg_u))
        t0 = _time.perf_counter()
        try:
            entry_resp = self._request_keepalive("POST", "/fapi/v1/order", params, signed=True, timeout=8.0)
        except Exception as e:
            parsed = self._parse_order_error(e)
            parsed["ok"] = False
            parsed["latency_ms"] = round((_time.perf_counter() - t0) * 1000, 1)
            return parsed
        latency_ms = round((_time.perf_counter() - t0) * 1000, 1)
        # A 200 is not a fill. An empty body proves nothing, and a thin book can expire a
        # MARKET order part-filled or unfilled.
        if not isinstance(entry_resp, dict) or not entry_resp.get("orderId"):
            return {
                "ok": False,
                "error": "order_response_unreadable",
                "retryable": True,
                "outcome_unknown": True,
                "latency_ms": latency_ms,
            }
        status = str(entry_resp.get("status") or "").upper()
        executed = _float_or_none(entry_resp.get("executedQty"))
        if status and executed is not None and executed <= 0:
            if status in ("NEW", "PARTIALLY_FILLED"):
                return {
                    "ok": False,
                    "error": f"order_not_final:{status}",
                    "retryable": True,
                    "outcome_unknown": True,
                    "latency_ms": latency_ms,
                }
            return {
                "ok": False,
                "error": f"order_unfilled:{status}",
                "retryable": False,
                "latency_ms": latency_ms,
            }
        partial = bool(status and executed is not None and 0 < executed < qty - 1e-12)
        fill = float(entry_resp.get("avgPrice") or 0)
        if fill <= 0:
            # Testnet (and busy mainnet) can answer RESULT with avgPrice 0. Booking the signal
            # tick instead put TP maths and the desk's entry off the real fill (0.04123 vs 0.04100).
            fill = self._order_avg_price(sym, entry_resp.get("orderId"))
        fill = fill or price
        return {
            "ok": True,
            "symbol": sym,
            "side": side_u,
            "quantity": executed if partial else qty,
            "partial": partial,
            "fill_price": fill,
            "order_id": entry_resp.get("orderId"),
            "latency_ms": latency_ms,
            "retryable": False,
        }

    def _order_avg_price(self, symbol: str, order_id: Any, tries: int = 3) -> float:
        """Average fill price of a just-placed order (0.0 when Binance has none yet)."""
        if not order_id:
            return 0.0
        for i in range(max(1, tries)):
            try:
                o = self._request_keepalive(
                    "GET",
                    "/fapi/v1/order",
                    {"symbol": symbol.upper(), "orderId": order_id},
                    signed=True,
                    timeout=5.0,
                    bypass_rest_cool=True,
                )
                px = float((o or {}).get("avgPrice") or 0)
                if px > 0:
                    return px
            except Exception as e:
                log.debug("order avgPrice %s #%s: %s", symbol, order_id, e)
            time.sleep(0.15 * (i + 1))
        return 0.0

    def place_tp_market(
        self,
        symbol: str,
        entry_side: str,
        stop_price: float,
        quantity: float,
        *,
        client_id: str,
    ) -> dict[str, Any]:
        sym = symbol.upper()
        info = self.get_symbol_spec(sym)
        self.cfg.symbol = sym
        sp = round_to_tick(float(stop_price), info["tickSize"])
        qty = round_to_step(float(quantity), info["stepSize"])
        exit_side = "SELL" if entry_side.upper() == "BUY" else "BUY"
        params = self._conditional_close_params(
            symbol=sym,
            exit_side=exit_side,
            order_type="TAKE_PROFIT_MARKET",
            stop_price=sp,
            quantity=qty,
            client_order_id=client_id,
            entry_side=entry_side,
        )
        try:
            resp = self._post_conditional(params, keepalive=True)
            return {"ok": True, "order_id": resp.get("orderId")}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def place_sl_market(
        self,
        symbol: str,
        entry_side: str,
        stop_price: float,
        quantity: float,
        *,
        client_id: str,
    ) -> dict[str, Any]:
        """Resting STOP_MARKET on Binance at the bot's own stop level. Triggers on last price
        (CONTRACT_PRICE), the same price the bot's INVALIDATION rule reads, and keeps working
        when the bot is down or a 1-second tick gap jumps past the level (MIRA Dec 14: -10%)."""
        sym = symbol.upper()
        info = self.get_symbol_spec(sym)
        self.cfg.symbol = sym
        sp = round_to_tick(float(stop_price), info["tickSize"])
        qty = round_to_step(float(quantity), info["stepSize"])
        exit_side = "SELL" if entry_side.upper() == "BUY" else "BUY"
        params = self._conditional_close_params(
            symbol=sym,
            exit_side=exit_side,
            order_type="STOP_MARKET",
            stop_price=sp,
            quantity=qty,
            client_order_id=client_id,
            entry_side=entry_side,
            working_type="CONTRACT_PRICE",
        )
        try:
            resp = self._post_conditional(params, keepalive=True)
            return {"ok": True, "order_id": resp.get("orderId")}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def symbol_spec(self, symbol: str | None = None, pip_size: float | None = None) -> dict[str, Any]:
        sym = (symbol or self.cfg.symbol).upper()
        # Shared cache: this used to download all of exchangeInfo (~1.3 s) on every app start, and
        # swapped cfg.symbol while other threads were reading it.
        info = self.get_symbol_spec(sym)
        pip = pip_size if pip_size and pip_size > 0 else self.cfg.pip_size
        tick = info["tickSize"]
        return {
            "symbol": info["symbol"],
            "point": tick,
            "digits": info["pricePrecision"],
            "spread_points": 0,
            "spread_ticks": 0.0,
            "spread_pips": 0.0,
            "spread_price": 0.0,
            "tick_size": tick,
            "step_size": info["stepSize"],
            "min_qty": info["minQty"],
            "max_qty": info["maxQty"],
            "min_notional": info.get("minNotional", 5.0),
            "strategy_tick_size": pip,
            "pip_size": pip,
            "usd_per_tick_per_contract": None,
            "usd_per_pip_per_lot": None,
            "volume_min": info["minQty"],
            "volume_step": info["stepSize"],
            "volume_max": info["maxQty"],
        }

    def _ensure_margin_setup(self) -> None:
        sym = self.cfg.symbol.upper()
        try:
            self._request(
                "POST",
                "/fapi/v1/marginType",
                {"symbol": sym, "marginType": self.cfg.margin_type},
                signed=True,
            )
        except RuntimeError as e:
            if "No need to change" not in str(e):
                log.warning("marginType: %s", e)
        try:
            self._request(
                "POST",
                "/fapi/v1/leverage",
                {"symbol": sym, "leverage": int(self.cfg.leverage)},
                signed=True,
            )
        except RuntimeError as e:
            log.warning("leverage: %s", e)

    def warm_order_cache(self) -> None:
        """Background prep after login — margin + symbol filters for first market order."""
        if self.cfg.paper or not self.cfg.api_key:
            return
        self._ensure_margin_setup()
        try:
            self.load_all_symbol_specs(force=True)
            self.ensure_hedge_mode()
            self.sync_server_time(force=True)
            self.align_isolated_margin_open_symbols()
        except Exception as e:
            log.warning("warm_order_cache: %s", e)

    def ensure_hedge_mode(self) -> tuple[bool, str]:
        """Multi-leg scanner requires hedge mode — enable dual-side positions if needed."""
        if self.cfg.paper:
            return True, ""
        if self.is_hedge_mode():
            return True, ""
        try:
            self._request(
                "POST",
                "/fapi/v1/positionSide/dual",
                {"dualSidePosition": "true"},
                signed=True,
            )
            self._hedge_mode = True
            log.info("enabled Binance hedge (dual-side) position mode")
            return True, ""
        except RuntimeError as e:
            msg = str(e)
            if "No need to change" in msg:
                self._hedge_mode = True
                return True, ""
            log.warning("ensure_hedge_mode: %s", msg)
            return False, msg

    def confirmed_positions(
        self,
        symbol: str | None = None,
        *,
        max_age_s: float = POSITIONS_SHARE_S,
        bypass_rest_cool: bool = False,
    ) -> list[dict[str, Any]]:
        """Hot-path book: reuse a fresh *confirmed* snapshot; else force REST.

        Never invents flat from sticky on error (raises PositionsUnavailable).
        Cuts per-tick force spam that caused live 429 → false SHORT_GONE.

        Default share is POSITIONS_SHARE_S (30s) — the old 1.5s default re-hit
        full-book positionRisk every manage tick and burned the Sep quiet edge.
        While REST-cool / weight-pause is engaged, trust last_good longer.
        """
        sym = (symbol or "").upper() or None
        now = time.time()
        age = now - float(self._last_good_positions_ts or 0.0)
        cool_left = 0.0 if bypass_rest_cool else self.rest_cooling_left()
        age_limit = max(0.05, float(max_age_s))
        if cool_left > 0.05:
            age_limit = max(age_limit, 30.0)
        # Flat book: trust empty snapshot longer — idle force spam was burning weight alone.
        if self._last_good_positions_ts > 0 and not self._last_good_positions:
            age_limit = max(age_limit, POSITIONS_SHARE_FLAT_S)
        weight_left = self._weight_pause_left()
        if weight_left > 0.05:
            age_limit = max(age_limit, POSITIONS_SHARE_FLAT_S)
        if self._last_good_positions_ts > 0 and age <= age_limit:
            rows = list(self._last_good_positions)
            if sym:
                rows = [p for p in rows if str(p.get("symbol") or "").upper() == sym]
            return rows
        # Weight pause: never force-spam positionRisk (would only raise / log every tick).
        if weight_left > 0.05 and not bypass_rest_cool:
            if self._last_good_positions_ts > 0:
                rows = list(self._last_good_positions)
                if sym:
                    rows = [p for p in rows if str(p.get("symbol") or "").upper() == sym]
                return rows
            raise PositionsUnavailable(
                f"REST cooling (weight) {weight_left:.0f}s — positions unconfirmed"
            )
        if cool_left > 0.05 and not bypass_rest_cool:
            raise PositionsUnavailable(
                f"REST cooling ({self._rest_cool_reason or 'rate'}) "
                f"{cool_left:.0f}s — positions unconfirmed"
            )
        return self.positions(sym, force=True, bypass_rest_cool=bypass_rest_cool)

    def exchange_short_qty(self, symbol: str | None = None, *, max_age_s: float = POSITIONS_SHARE_S) -> float:
        """Open short leg size on symbol (hedge SHORT or one-way SELL)."""
        sym = (symbol or self.cfg.symbol).upper()
        total = 0.0
        for p in self.confirmed_positions(sym, max_age_s=max_age_s):
            if str(p.get("symbol") or "").upper() != sym:
                continue
            pos_side = str(p.get("positionSide") or "").upper()
            side = str(p.get("type") or p.get("side") or "").upper()
            if pos_side == "LONG":
                continue
            if side == "SELL" or pos_side == "SHORT":
                total += float(p.get("volume") or 0)
        return total

    def exchange_long_qty(self, symbol: str | None = None, *, max_age_s: float = POSITIONS_SHARE_S) -> float:
        """Open long leg size on symbol (hedge LONG or one-way BUY)."""
        sym = (symbol or self.cfg.symbol).upper()
        total = 0.0
        for p in self.confirmed_positions(sym, max_age_s=max_age_s):
            if str(p.get("symbol") or "").upper() != sym:
                continue
            pos_side = str(p.get("positionSide") or "").upper()
            side = str(p.get("type") or p.get("side") or "").upper()
            if pos_side == "SHORT":
                continue
            if side == "BUY" or pos_side == "LONG":
                total += float(p.get("volume") or 0)
        return total

    def _position_side_param_for_leg(self, side: str, leg: str) -> dict[str, str]:
        """Map order to hedge positionSide by side — BUY→LONG, SELL→SHORT.

        Primary leg SHORT is side SELL and opens SHORT. Recovery hedges use leg
        LONG1/LONG2 with side BUY and MUST open LONG, not reduce the primary SHORT.
        """
        if not self.is_hedge_mode():
            return {}
        side_u = (side or "").upper()
        if side_u == "SELL":
            return {"positionSide": "SHORT"}
        if side_u == "BUY":
            return {"positionSide": "LONG"}
        return self._position_side_param(side)

    def _position_side_param(self, side: str, *, reduce: bool = False) -> dict[str, str]:
        """Hedge mode requires positionSide on orders; one-way mode omits it."""
        if not self.is_hedge_mode():
            return {}
        side_u = side.upper()
        if reduce:
            # Closing LONG → SELL + LONG; closing SHORT → BUY + SHORT
            pos = "LONG" if side_u == "SELL" else "SHORT"
        else:
            pos = "LONG" if side_u == "BUY" else "SHORT"
        return {"positionSide": pos}

    def _market_close_params(
        self,
        *,
        symbol: str,
        side: str,
        quantity: float,
        client_order_id: str,
        hedge_position_side: str | None = None,
        entry_side_for_reduce: str | None = None,
    ) -> dict[str, Any]:
        """
        Build a reduce/close MARKET order.
        Hedge mode: positionSide only (reduceOnly rejected with -1106).
        One-way mode: reduceOnly only.
        """
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": side.upper(),
            "type": "MARKET",
            "quantity": quantity,
            "newClientOrderId": client_order_id[:36],
            "newOrderRespType": "RESULT",
        }
        hedge = hedge_position_side.upper() if hedge_position_side else ""
        # A live LONG/SHORT row is hedge mode. A failed positionSide/dual read
        # must not drop that side and send reduceOnly — Binance rejects it (-4061).
        if hedge in ("LONG", "SHORT"):
            params["positionSide"] = hedge
        elif self.is_hedge_mode():
            params.update(self._position_side_param(side.upper(), reduce=True))
        else:
            params["reduceOnly"] = "true"
        return params

    def _conditional_close_params(
        self,
        *,
        symbol: str,
        exit_side: str,
        order_type: str,
        stop_price: float,
        quantity: float,
        client_order_id: str,
        entry_side: str,
        working_type: str = "MARK_PRICE",
    ) -> dict[str, Any]:
        """TP/SL reduce orders — hedge mode must not include reduceOnly."""
        params: dict[str, Any] = {
            "symbol": symbol.upper(),
            "side": exit_side.upper(),
            "type": order_type,
            "stopPrice": stop_price,
            "quantity": quantity,
            "workingType": working_type,
            "newClientOrderId": client_order_id[:36],
        }
        if self.is_hedge_mode():
            params.update(self._position_side_param(exit_side, reduce=True))
        else:
            params["reduceOnly"] = "true"
        return params

    @staticmethod
    def _algo_params(params: dict[str, Any]) -> dict[str, Any]:
        """Classic conditional params → Algo Order API (POST /fapi/v1/algoOrder).
        Binance moved STOP/TAKE_PROFIT(_MARKET)/TRAILING to the Algo service; the classic
        endpoint now answers -4120 "Order type not supported for this endpoint"."""
        out = {k: v for k, v in params.items() if k not in ("stopPrice", "newClientOrderId")}
        out["algoType"] = "CONDITIONAL"
        if "stopPrice" in params:
            out["triggerPrice"] = params["stopPrice"]
        if params.get("newClientOrderId"):
            out["clientAlgoId"] = str(params["newClientOrderId"])[:36]
        return out

    def _post_conditional(self, params: dict[str, Any], *, keepalive: bool = False) -> dict[str, Any]:
        """Place a TP/SL trigger order via the Algo service. Returns the response with
        orderId = algoId so callers written for the classic endpoint keep working."""
        send = self._request_keepalive if keepalive else self._request
        kw: dict[str, Any] = {"signed": True}
        if keepalive:
            kw["timeout"] = 8.0
        resp = send("POST", "/fapi/v1/algoOrder", self._algo_params(params), **kw) or {}
        resp = dict(resp)
        resp.setdefault("orderId", resp.get("algoId"))
        resp["algo"] = True
        return resp

    def _validate_order_qty(self, qty: float, price: float, info: dict[str, Any]) -> tuple[float, str | None]:
        step = float(info.get("stepSize") or 0.001)
        qty = round_to_step(qty, step)
        if qty < float(info.get("minQty") or 0):
            qty = float(info["minQty"])
        max_q = float(info.get("marketMaxQty") or info.get("maxQty") or 0.0)
        lot_max = float(info.get("maxQty") or 0.0)
        if lot_max > 0:
            max_q = min(max_q, lot_max) if max_q > 0 else lot_max
        if max_q > 0 and qty > max_q:
            qty = round_to_step(max_q, step)
            if qty > max_q:
                qty = max(float(info.get("minQty") or 0), round_to_step(max_q - step, step))
        notional = qty * price
        min_n = float(info.get("minNotional", info.get("min_notional", 5.0)))
        if notional < min_n:
            return qty, f"notional {notional:.4f} below min {min_n} USDT"
        return qty, None

    def symbol_margin_type(self, symbol: str | None = None) -> str:
        sym = (symbol or self.cfg.symbol).upper()
        if self.cfg.paper:
            return self.cfg.margin_type.upper()
        for p in list(getattr(self, "_last_good_positions", None) or []):
            if str(p.get("symbol") or "").upper() != sym:
                continue
            mt = str(p.get("margin_type") or "").upper()
            if mt in ("ISOLATED", "CROSS"):
                return mt
        if bool(getattr(self.cfg, "testnet", False)):
            return self.cfg.margin_type.upper()
        try:
            rows = self._request("GET", "/fapi/v2/positionRisk", {"symbol": sym}, signed=True)
            if rows:
                mt = str(rows[0].get("marginType", self.cfg.margin_type)).upper()
                if mt in ("ISOLATED", "CROSS"):
                    return mt
        except RuntimeError as e:
            log.warning("symbol_margin_type: %s", e)
        return self.cfg.margin_type.upper()

    def set_margin_type(self, margin_type: str, symbol: str | None = None) -> dict[str, Any]:
        """Scanner always uses ISOLATED — align with Binance per-position margin."""
        sym = (symbol or self.cfg.symbol).upper()
        mt = "ISOLATED"
        if self.cfg.paper:
            self.cfg.margin_type = mt
            return {"ok": True, "margin_type": mt, "symbol": sym}
        if not self.cfg.api_key:
            return {"ok": False, "error": "not connected"}
        try:
            self._request(
                "POST",
                "/fapi/v1/marginType",
                {"symbol": sym, "marginType": mt},
                signed=True,
            )
            self.cfg.margin_type = mt
            return {"ok": True, "margin_type": mt, "symbol": sym}
        except RuntimeError as e:
            msg = str(e)
            if "No need to change" in msg:
                self.cfg.margin_type = mt
                return {"ok": True, "margin_type": mt, "symbol": sym, "note": "already_set"}
            return {"ok": False, "error": msg}

    def _log_leverage_unconfirmed(self, symbol: str, message: str) -> None:
        now = time.monotonic()
        book = getattr(self, "_lev_unconfirmed_log", None)
        if book is None:
            book = self._lev_unconfirmed_log = {}
        sym = symbol.upper()
        if now - float(book.get(sym) or 0.0) < 30.0:
            return
        book[sym] = now
        log.warning("%s", message)

    def _exchange_leverage_or_none(self, symbol: str) -> int | None:
        """Exchange leverage, or None when the read failed. Never invent the target."""
        sym = symbol.upper()
        if self.cfg.paper:
            return int(self.cfg.leverage)
        # Sticky book first — testnet positionRisk (even symbol-scoped) re-armed HARD.
        for p in list(getattr(self, "_last_good_positions", None) or []):
            if str(p.get("symbol") or "").upper() != sym:
                continue
            try:
                lev = int(float(p.get("exchange_leverage") or 0))
            except (TypeError, ValueError):
                lev = 0
            if lev > 0:
                return lev
        # A paused minute must not reserve more weight on every manage tick.
        if self.rest_ban_left() > 0 or self._weight_pause_left() > 0.05:
            return None
        if bool(getattr(self.cfg, "testnet", False)):
            return None
        try:
            rows = self._request("GET", "/fapi/v2/positionRisk", {"symbol": sym}, signed=True)
        except Exception as e:
            self._log_leverage_unconfirmed(sym, f"symbol_leverage: {e}")
            return None
        if not rows:
            return None
        try:
            lev = int(float(rows[0].get("leverage") or 0))
        except (TypeError, ValueError):
            return None
        return lev if lev > 0 else None

    def _sticky_symbol_has_open_volume(self, symbol: str) -> bool:
        """True when last-good book shows a live leg. No REST — testnet must not read positionRisk."""
        sym = symbol.upper()
        for p in list(getattr(self, "_last_good_positions", None) or []):
            if str(p.get("symbol") or "").upper() != sym:
                continue
            try:
                vol = abs(float(p.get("volume") or p.get("positionAmt") or 0.0))
            except (TypeError, ValueError):
                vol = 0.0
            if vol > 1e-12:
                return True
        return False

    def symbol_leverage(self, symbol: str | None = None) -> int:
        sym = (symbol or self.cfg.symbol).upper()
        if self.cfg.paper:
            return int(self.cfg.leverage)
        lev = self._exchange_leverage_or_none(sym)
        if lev:
            return lev
        return int(self.cfg.leverage)

    def _remember_account(self, acct: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(acct, dict):
            return acct
        # Only cache rows that carry real balances — never sticky a cool-path stub.
        if "balance" in acct or "equity" in acct or "profit" in acct:
            self._last_good_account = dict(acct)
            self._last_good_account_ts = time.time()
        return acct

    def note_account_update(self, a: dict[str, Any] | None) -> None:
        """Binance private-stream ACCOUNT_UPDATE: the wallet balance pushed by the exchange.

        REST balance reads are skipped during weight pauses (frequent on testnet), which left the
        desk showing a wallet minutes old (Dec 14: 4941.97 shown, 4952.75 real). Every balance
        change (fills, fees, funding, transfers) arrives here first, so apply it at once.
        """
        if not isinstance(a, dict):
            return
        wb = None
        for row in a.get("B") or []:
            if str(row.get("a") or "").upper() == "USDT":
                try:
                    wb = float(row.get("wb"))
                except (TypeError, ValueError):
                    wb = None
        if wb is None:
            return
        prev = dict(self._last_good_account or {})
        old = prev.get("balance")
        profit = float(prev.get("profit") or 0.0)
        acct = {
            "login": prev.get("login") or (self.cfg.api_key[:8] + "…" if self.cfg.api_key else ""),
            "server": "testnet" if self.cfg.testnet else "mainnet",
            "currency": "USDT",
            "trade_allowed": True,
            "leverage": prev.get("leverage", int(self.cfg.leverage)),
            "margin_type": prev.get("margin_type", self.cfg.margin_type),
            **{k: v for k, v in prev.items() if k not in ("stale", "warning")},
            "balance": wb,
            "equity": wb + profit,
            "profit": profit,
        }
        if old is not None and prev.get("margin_free") is not None:
            acct["margin_free"] = float(prev["margin_free"]) + (wb - float(old))
        self._last_good_account = acct
        self._last_good_account_ts = time.time()
        self._account_stream_ts = time.time()
        reason = str(a.get("m") or "")
        if reason and reason not in ("ORDER",):
            log.info("ACCOUNT_UPDATE %s wallet=%.4f (was %s)", reason, wb, old)

    def account_stream_live(self) -> bool:
        return bool(getattr(self, "_user_stream_live", False))

    def _sticky_account(self, *, warning: str | None = None) -> dict[str, Any]:
        if self._last_good_account:
            out = dict(self._last_good_account)
            # With the private stream up, every wallet change is pushed to us — the cached
            # balance is current even when REST is paused.
            if self.account_stream_live():
                out.pop("stale", None)
                out.pop("warning", None)
                return out
            out["stale"] = True
            if warning:
                out["warning"] = warning
            return out
        return {
            "trade_allowed": True,
            "server": "testnet" if self.cfg.testnet else "mainnet",
            "currency": "USDT",
            "stale": True,
            **({"warning": warning} if warning else {}),
        }

    def _spendable_margin(self, wallet: float, free: float, upnl: float, withdraw: float) -> float:
        """Free margin shown and cached for orders.

        Testnet availableBalance (and sometimes maxWithdrawAmount) can sit far
        above the wallet after a balance reset. Spendable funds stay on the wallet,
        plus open profit, while a trade is open.
        """
        if wallet <= 0:
            return max(0.0, free)
        if free > wallet * 1.25:
            ceiling = wallet + max(upnl, 0.0)
            if 0 < withdraw <= ceiling * 1.25:
                ceiling = max(ceiling, withdraw)
            return min(free, ceiling)
        return max(0.0, free)

    def _account_info_from_balance(self) -> dict[str, Any] | None:
        """Light wallet via /fapi/v2/balance (keeps testnet status off the /account bomb)."""
        rows = self._request("GET", "/fapi/v2/balance", signed=True)
        if not isinstance(rows, list):
            rows = [rows] if rows else []
        usdt = next((r for r in rows if str(r.get("asset") or "").upper() == "USDT"), None) or {}
        total = float(usdt.get("balance") or usdt.get("crossWalletBalance") or 0)
        avail = float(usdt.get("availableBalance") or total)
        # Balance endpoint has no UPNL. Sum the open legs' unrealized profit from the last
        # position read (no extra REST); the old sticky account profit stayed 0 on testnet.
        sticky_profit = 0.0
        if self._sticky_positions():
            try:
                legs = self.cached_positions() or []
                sticky_profit = sum(float(p.get("profit") or 0) for p in legs)
            except Exception:
                sticky_profit = float((self._last_good_account or {}).get("profit") or 0.0)
        free = self._spendable_margin(total, avail, sticky_profit, avail)
        acct = {
            "login": self.cfg.api_key[:8] + "…",
            "server": "testnet" if self.cfg.testnet else "mainnet",
            "balance": total,
            "equity": total + sticky_profit,
            "margin": max(0.0, total - avail),
            "margin_free": free,
            "profit": sticky_profit,
            "currency": "USDT",
            "trade_allowed": True,
            "leverage": int(self.cfg.leverage),
            "margin_type": self.cfg.margin_type,
        }
        return self._remember_account(acct)

    def account_info_light(self) -> dict[str, Any] | None:
        """Single Binance account call — for login/status hot paths."""
        if self.cfg.paper:
            return self.account_info()
        # Frontend status polls must not re-enter /account every few seconds (HARD loop).
        if (
            self._last_good_account
            and (time.time() - float(getattr(self, "_last_good_account_ts", 0.0) or 0.0))
            < ACCOUNT_INFO_TTL_S
        ):
            return dict(self._last_good_account)
        if self._weight_pause_left() > 0.05 or self.rest_cooling_left() > 0.25:
            return self._sticky_account(warning=self._rest_cool_reason or "weight")
        used = float(getattr(self, "_used_weight_1m", 0.0) or 0.0)
        minute = int(time.time() // 60)
        if int(getattr(self, "_used_weight_minute", -1)) == minute and used >= FULL_BOOK_WEIGHT_GATE:
            return self._sticky_account(warning="weight")
        # Testnet: /account is a measured weight bomb — status uses /balance instead.
        if bool(getattr(self.cfg, "testnet", False)):
            return self._account_info_from_balance()
        data = self._request("GET", "/fapi/v2/account", signed=True)
        total = float(data.get("totalWalletBalance", 0))
        upnl = float(data.get("totalUnrealizedProfit", 0))
        margin = float(data.get("totalPositionInitialMargin", 0))
        free = self._spendable_margin(
            total,
            float(data.get("availableBalance", 0)),
            upnl,
            float(data.get("maxWithdrawAmount", 0) or 0),
        )
        acct = {
            "login": self.cfg.api_key[:8] + "…",
            "server": "testnet" if self.cfg.testnet else "mainnet",
            "balance": total,
            "equity": total + upnl,
            "margin": margin,
            "margin_free": free,
            "profit": upnl,
            "currency": "USDT",
            "trade_allowed": True,
            "leverage": int(self.cfg.leverage),
            "margin_type": self.cfg.margin_type,
        }
        return self._remember_account(acct)

    def status_snapshot(self, *, skip_ping: bool = False, light: bool = False) -> dict[str, Any]:
        if self.cfg.paper:
            return {
                "connected": True,
                "mode": "paper",
                "testnet": self.cfg.testnet,
                "account": self.account_info(),
            }
        if not self.cfg.api_key or not self.cfg.api_secret:
            return {"connected": False, "mode": "unconfigured", "testnet": self.cfg.testnet}
        # Already cooling / weight-paused — never wipe floating/balance; skip REST hammering.
        cool_left = self.rest_cooling_left()
        weight_left = self._weight_pause_left()
        if (cool_left > 0.25 or weight_left > 0.05) and self._last_good_account:
            reason = self._rest_cool_reason or ("weight" if weight_left > 0.05 else "REST cooling")
            left = cool_left if cool_left > weight_left else weight_left
            return {
                "connected": True,
                "mode": "testnet" if self.cfg.testnet else "live",
                "testnet": self.cfg.testnet,
                "account": self._sticky_account(warning=reason),
                "warning": f"{reason} ({left:.0f}s)",
                "stale": True,
                "rest_cool_s": cool_left,
            }
        try:
            if not skip_ping and not self.ping():
                env = "testnet.binancefuture.com" if self.cfg.testnet else "fapi.binance.com"
                return {
                    "connected": False,
                    "mode": "testnet" if self.cfg.testnet else "live",
                    "testnet": self.cfg.testnet,
                    "error": f"Cannot reach Binance {env} — check network or VPN",
                }
            acct = self.account_info_light() if light else self.account_info()
            self._connected = acct is not None
            return {
                "connected": self._connected,
                "mode": "testnet" if self.cfg.testnet else "live",
                "account": acct,
                "testnet": self.cfg.testnet,
            }
        except Exception as e:
            log.error("status_snapshot: %s", e)
            msg = str(e)
            # Fail soft while REST is cooling — keep last-known balance/floating, never wipe to $0.
            if self._connected and ("cooling" in msg.lower() or "418" in msg or "429" in msg):
                return {
                    "connected": True,
                    "mode": "testnet" if self.cfg.testnet else "live",
                    "testnet": self.cfg.testnet,
                    "account": self._sticky_account(warning=msg),
                    "warning": msg,
                    "stale": True,
                    "rest_cool_s": self.rest_cooling_left(),
                }
            if self.cfg.testnet and re.search(r"invalid api-key|api-key format|signature", msg, re.I):
                msg = (
                    f"{msg} — use Futures keys from testnet.binancefuture.com "
                    "(not mainnet binance.com keys)"
                )
            elif not self.cfg.testnet and re.search(r"invalid api-key|api-key format|signature", msg, re.I):
                msg = f"{msg} — use mainnet Futures keys from binance.com (not testnet keys)"
            # Prefer sticky account over hard offline flash when we still have a session.
            if self._connected and self._last_good_account:
                return {
                    "connected": True,
                    "mode": "testnet" if self.cfg.testnet else "live",
                    "testnet": self.cfg.testnet,
                    "account": self._sticky_account(warning=msg),
                    "warning": msg,
                    "stale": True,
                }
            return {
                "connected": False,
                "mode": "testnet" if self.cfg.testnet else "live",
                "testnet": self.cfg.testnet,
                "error": msg,
            }

    def account_info(self) -> dict[str, Any] | None:
        if self.cfg.paper:
            return {
                "login": "PAPER",
                "server": "binance-paper",
                "balance": 50000.0,
                "equity": 50000.0,
                "margin": 0.0,
                "margin_free": 50000.0,
                "profit": 0.0,
                "currency": "USDT",
                "trade_allowed": True,
                "leverage": int(self.cfg.leverage),
                "margin_type": self.cfg.margin_type,
            }
        data = self._request("GET", "/fapi/v2/account", signed=True)
        total = float(data.get("totalWalletBalance", 0))
        upnl = float(data.get("totalUnrealizedProfit", 0))
        margin = float(data.get("totalPositionInitialMargin", 0))
        free = self._spendable_margin(
            total,
            float(data.get("availableBalance", 0)),
            upnl,
            float(data.get("maxWithdrawAmount", 0) or 0),
        )
        margin_type = self._account_margin_type_from_positions()
        acct = {
            "login": self.cfg.api_key[:8] + "…",
            "server": "testnet" if self.cfg.testnet else "mainnet",
            "balance": total,
            "equity": total + upnl,
            "margin": margin,
            "margin_free": free,
            "profit": upnl,
            "currency": "USDT",
            "trade_allowed": True,
            "leverage": self.symbol_leverage(),
            "margin_type": margin_type,
        }
        return self._remember_account(acct)

    def _account_margin_type_from_positions(self) -> str:
        """Reflect Binance — ISOLATED unless any open position is CROSS.

        Never force a full-book positionRisk here — that alone was HARD→418 on testnet.
        """
        try:
            open_pos = self.confirmed_positions(max_age_s=POSITIONS_SHARE_FLAT_S)
        except Exception:
            open_pos = list(getattr(self, "_last_good_positions", None) or [])
        if not open_pos:
            return self.symbol_margin_type()
        for p in open_pos:
            mt = str(p.get("margin_type") or "ISOLATED").upper()
            if mt == "CROSS":
                return "CROSS"
        return "ISOLATED"

    def _sticky_positions(self, symbol: str | None = None) -> list[dict[str, Any]] | None:
        """UI/hot-path sticky book. Non-empty last_good counts even if ts was never stamped."""
        rows = list(getattr(self, "_last_good_positions", None) or [])
        if not rows and not float(getattr(self, "_last_good_positions_ts", 0.0) or 0.0):
            cache = getattr(self, "_positions_cache", None)
            if cache:
                rows = list(cache)
        if not rows and float(getattr(self, "_last_good_positions_ts", 0.0) or 0.0) <= 0:
            return None
        if symbol:
            sym_u = symbol.upper()
            return [p for p in rows if str(p.get("symbol") or "").upper() == sym_u]
        return rows

    def _full_book_rest_allowed(self, *, bypass_rest_cool: bool = False) -> bool:
        """Full-book positionRisk is a testnet weight bomb — allow rarely when cold.

        Testnet: never discretionary. One call returns used-weight ~1.7k–3.8k and
        HARD→418 loops. Use /fapi/v2/account positions[] (weight ~5) instead.
        """
        # Testnet: never full-book positionRisk (even close bypass) — use account / symbol scope.
        if bool(getattr(self.cfg, "testnet", False)):
            return False
        if bypass_rest_cool or self._in_close_path():
            return True
        if self._weight_pause_left() > 0.05:
            return False
        used = float(getattr(self, "_used_weight_1m", 0.0) or 0.0)
        minute = int(time.time() // 60)
        if int(getattr(self, "_used_weight_minute", -1)) == minute and used >= FULL_BOOK_WEIGHT_GATE:
            return False
        last = float(getattr(self, "_last_full_book_mono", 0.0) or 0.0)
        if last > 0.0 and (time.monotonic() - last) < FULL_BOOK_MIN_INTERVAL_S:
            return False
        return True

    def _rows_to_position_legs(self, data: list[Any]) -> list[dict[str, Any]]:
        """Normalize positionRisk / account.positions rows into desk leg dicts."""
        out: list[dict[str, Any]] = []
        for p in data:
            if not isinstance(p, dict):
                continue
            amt = float(p.get("positionAmt", 0) or 0)
            if abs(amt) < 1e-12:
                continue
            side = "BUY" if amt > 0 else "SELL"
            pos_side = str(p.get("positionSide") or "").upper()
            if not pos_side or pos_side == "BOTH":
                pos_side = "LONG" if amt > 0 else "SHORT"
            from leverage_policy import policy_display_leverage

            policy_lev = policy_display_leverage(side=side, position_side=pos_side)
            leg_label = "SHORT" if pos_side == "SHORT" else "LONG"
            out.append(
                {
                    "ticket": p.get("symbol"),
                    "symbol": p.get("symbol"),
                    "type": side,
                    "positionSide": pos_side,
                    "leg": leg_label,
                    "volume": abs(amt),
                    "price_open": float(p.get("entryPrice", 0) or 0),
                    "sl": 0.0,
                    "tp": 0.0,
                    # positionRisk says unRealizedProfit; /fapi/v2/account positions[] says
                    # unrealizedProfit — reading only one showed 0 floating on the account path.
                    "profit": float(p.get("unRealizedProfit", p.get("unrealizedProfit", 0)) or 0),
                    "magic": DEFAULT_MAGIC,
                    "liquidationPrice": float(p.get("liquidationPrice", 0) or 0),
                    "leverage": policy_lev,
                    "exchange_leverage": int(float(p.get("leverage", self.cfg.leverage) or self.cfg.leverage)),
                    "margin_type": str(p.get("marginType") or "ISOLATED").upper(),
                }
            )
        return out

    def _positions_from_account_book(
        self, *, force: bool = False, bypass_rest_cool: bool = False
    ) -> list[dict[str, Any]]:
        """Full open-book via /fapi/v2/account (weight ~5) — testnet-safe alternate to positionRisk."""
        last_m = float(getattr(self, "_account_book_mono", 0.0) or 0.0)
        sticky = self._sticky_positions()
        if (
            last_m > 0
            and (time.monotonic() - last_m) <= ACCOUNT_BOOK_MIN_INTERVAL_S
            and sticky is not None
        ):
            return list(sticky)
        if self._weight_pause_left() > 0.05 and not bypass_rest_cool:
            if sticky is not None:
                return list(sticky)
            if force:
                raise PositionsUnavailable(
                    f"REST cooling (weight) {self._weight_pause_left():.0f}s — account book unconfirmed"
                )
            return []
        # Testnet /account is a measured ~2k–3k used-weight bomb. Reuse sticky while
        # the book is still valid. Cold start (no sticky) and post-order invalidate
        # (account_book_mono reset to 0) still get one account read.
        if (
            bool(getattr(self.cfg, "testnet", False))
            and not bypass_rest_cool
            and not self._in_close_path()
            and sticky is not None
            and last_m > 0
        ):
            return list(sticky)
        used = float(getattr(self, "_used_weight_1m", 0.0) or 0.0)
        minute = int(time.time() // 60)
        if (
            not bypass_rest_cool
            and int(getattr(self, "_used_weight_minute", -1)) == minute
            and used >= FULL_BOOK_WEIGHT_GATE
        ):
            if sticky is not None:
                return list(sticky)
            if force:
                raise PositionsUnavailable("account book gated — weight hot")
            return []
        try:
            data = self._request(
                "GET",
                "/fapi/v2/account",
                signed=True,
                bypass_rest_cool=bypass_rest_cool,
            )
        except Exception as e:
            sticky = self._sticky_positions()
            if force and sticky is None:
                raise PositionsUnavailable(str(e)) from e
            if sticky is not None:
                return list(sticky)
            if force:
                raise PositionsUnavailable(str(e)) from e
            return []
        rows = data.get("positions") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            rows = []
        out = self._rows_to_position_legs(rows)
        now = time.time()
        self._positions_cache = list(out)
        self._positions_cache_ts = now
        self._last_good_positions = list(out)
        self._last_good_positions_ts = now
        self._account_book_mono = time.monotonic()
        self._book_fresh = list(out)
        self._book_fresh_ts = time.monotonic()
        return out

    def align_isolated_margin_open_symbols(self) -> dict[str, Any]:
        """Set ISOLATED on every symbol with an open position."""
        if self.cfg.paper or not self.cfg.api_key:
            return {"ok": True, "aligned": []}
        aligned: list[str] = []
        errors: list[dict[str, str]] = []
        for p in self.positions(force=True):
            sym = str(p.get("symbol") or "").upper()
            if not sym:
                continue
            mt = str(p.get("margin_type") or "").upper()
            if mt == "ISOLATED":
                aligned.append(sym)
                continue
            r = self.set_margin_type("ISOLATED", sym)
            if r.get("ok"):
                aligned.append(sym)
            else:
                errors.append({"symbol": sym, "error": str(r.get("error") or "margin_failed")})
        self.invalidate_positions_cache()
        return {"ok": len(errors) == 0, "aligned": aligned, "errors": errors or None}

    def _cached_book_ticker(self, sym: str, *, max_age_s: float) -> dict[str, Any] | None:
        ent = self._book_ticker_cache.get(sym)
        if not ent:
            return None
        ts, tick = ent
        if time.time() - ts > max_age_s:
            return None
        return dict(tick)

    def _store_book_ticker(self, sym: str, tick: dict[str, Any]) -> dict[str, Any]:
        self._book_ticker_cache[sym] = (time.time(), dict(tick))
        return tick

    def book_ticker(self, symbol: str | None = None) -> dict[str, Any] | None:
        """Best bid/ask — WS/cache first. REST only when cool/weight allow (Sep quiet rein)."""
        sym = (symbol or self.cfg.symbol or "").upper()
        if not sym:
            return None
        # 1) Live WS (or other injected provider).
        provider = getattr(self, "_tick_provider", None)
        if callable(provider):
            try:
                tick = provider(sym)
                if tick and float(tick.get("bid") or 0) > 0 and float(tick.get("ask") or 0) > 0:
                    out = {
                        "symbol": sym,
                        "bid": float(tick["bid"]),
                        "ask": float(tick["ask"]),
                        "time": int(tick.get("time") or time.time() * 1000),
                        "source": str(tick.get("source") or "provider"),
                    }
                    return self._store_book_ticker(sym, out)
            except Exception as e:
                log.debug("tick_provider %s: %s", sym, e)
        # 2) Fresh local cache.
        cached = self._cached_book_ticker(sym, max_age_s=BOOK_TICKER_CACHE_TTL_S)
        if cached:
            return cached
        # 3) Under weight/REST cool: serve stale cache (up to 60s) — never fire REST.
        weight_left = self._weight_pause_left()
        cool_left = self.rest_cooling_left()
        if weight_left > 0.05 or cool_left > 0.05:
            stale = self._cached_book_ticker(sym, max_age_s=60.0)
            if stale:
                return stale
            return None
        # 4) REST fallback (slow path).
        try:
            data = self._request("GET", "/fapi/v1/ticker/bookTicker", {"symbol": sym})
        except Exception as e:
            log.debug("book_ticker REST %s: %s", sym, e)
            return self._cached_book_ticker(sym, max_age_s=60.0)
        bid = float(data.get("bidPrice", 0))
        ask = float(data.get("askPrice", 0))
        if bid <= 0 or ask <= 0:
            return None
        return self._store_book_ticker(
            sym,
            {"symbol": sym, "bid": bid, "ask": ask, "time": int(time.time() * 1000), "source": "rest"},
        )

    def tick(self, symbol: str | None = None) -> dict[str, Any] | None:
        return self.book_ticker(symbol)

    def mark_price(self, symbol: str | None = None) -> float:
        """Mark price for price-band math — 0 when unavailable. Cached; no REST under cool."""
        sym = (symbol or self.cfg.symbol or "").upper()
        if not sym:
            return 0.0
        ent = self._mark_price_cache.get(sym)
        if ent and time.time() - ent[0] <= MARK_PRICE_CACHE_TTL_S:
            return float(ent[1])
        if self._weight_pause_left() > 0.05 or self.rest_cooling_left() > 0.05:
            return float(ent[1]) if ent else 0.0
        try:
            data = self._request("GET", "/fapi/v1/premiumIndex", {"symbol": sym}, timeout=5.0)
        except Exception as e:
            log.debug("mark_price %s: %s", sym, e)
            return float(ent[1]) if ent else 0.0
        if isinstance(data, list):
            data = data[0] if data else {}
        if not isinstance(data, dict):
            return float(ent[1]) if ent else 0.0
        try:
            px = max(0.0, float(data.get("markPrice") or 0))
        except (TypeError, ValueError):
            return float(ent[1]) if ent else 0.0
        if px > 0:
            self._mark_price_cache[sym] = (time.time(), px)
        return px

    def _klines_base_url(self) -> str:
        """Public klines — mainnet has full XAUUSDT history; testnet is too shallow for backtests."""
        if _truthy(os.environ.get("BINANCE_KLINES_TESTNET", "0")):
            return self.base_url
        return MAINNET

    def bars_interval(self, symbol: str | None = None, interval: str = "1m", count: int = 20) -> list[dict[str, Any]]:
        """Public klines for any interval (used to seed scanner rolling windows)."""
        sym = (symbol or self.cfg.symbol).upper()
        n = max(2, min(1500, int(count)))
        iv = (interval or "1m").strip() or "1m"
        data = self._request(
            "GET",
            "/fapi/v1/klines",
            {"symbol": sym, "interval": iv, "limit": n},
            base_url=self._klines_base_url(),
            timeout=20.0,
        )
        return self._klines_to_bars(data)

    def bars_m30(self, symbol: str | None = None, count: int = 320) -> list[dict[str, Any]]:
        return self.bars_interval(symbol, interval="30m", count=max(50, min(1500, int(count))))

    def bars_m30_range(self, symbol: str | None = None, from_ms: int = 0, to_ms: int = 0) -> list[dict[str, Any]]:
        """M30 OHLC between UTC epoch ms (inclusive start). Paginates Binance klines."""
        sym = (symbol or self.cfg.symbol).upper()
        t0 = max(0, int(from_ms))
        t1 = max(t0 + 1, int(to_ms))
        out: list[dict[str, Any]] = []
        cursor = t0
        m30_ms = 30 * 60 * 1000
        klines_base = self._klines_base_url()
        while cursor < t1:
            data = self._request(
                "GET",
                "/fapi/v1/klines",
                {
                    "symbol": sym,
                    "interval": "30m",
                    "startTime": cursor,
                    "endTime": t1,
                    "limit": 1500,
                },
                base_url=klines_base,
            )
            if not data:
                break
            chunk = self._klines_to_bars(data)
            if not chunk:
                break
            for bar in chunk:
                if bar["t"] <= t1:
                    out.append(bar)
            last_t = chunk[-1]["t"]
            next_cursor = last_t + m30_ms
            if next_cursor <= cursor:
                break
            cursor = next_cursor
            if len(data) < 1500:
                break
        if not out:
            return []
        dedup: dict[int, dict[str, Any]] = {b["t"]: b for b in out}
        return sorted(dedup.values(), key=lambda b: b["t"])

    def _klines_to_bars(self, data: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for k in data or []:
            out.append(
                {
                    "t": int(k[0]),
                    "o": float(k[1]),
                    "h": float(k[2]),
                    "l": float(k[3]),
                    "c": float(k[4]),
                }
            )
        return out

    def realized_pnl_for_order(self, symbol: str, order_id: int | None) -> tuple[float, float]:
        """Sum realized PnL and commission from userTrades for a filled order."""
        if not order_id or not self.cfg.api_key:
            return 0.0, 0.0
        sym = symbol.upper()
        try:
            rows = self._request(
                "GET",
                "/fapi/v1/userTrades",
                {"symbol": sym, "orderId": int(order_id)},
                signed=True,
            )
        except Exception as e:
            log.warning("realized_pnl_for_order %s #%s: %s", sym, order_id, e)
            return 0.0, 0.0
        rpnl = 0.0
        comm = 0.0
        for t in rows or []:
            rpnl += float(t.get("realizedPnl", 0))
            comm += float(t.get("commission", 0))
        return rpnl, comm

    def _estimate_close_pnl(self, pos_side: str, entry: float, fill: float, qty: float) -> float:
        if entry <= 0 or fill <= 0 or qty <= 0:
            return 0.0
        if pos_side == "BUY":
            return (fill - entry) * qty
        return (entry - fill) * qty

    def _sanitize_fill_price(
        self,
        symbol: str,
        exit_side: str,
        fill: float,
        entry: float | None = None,
    ) -> float:
        """Reject absurd avgPrice (e.g. 1.0 on a 0.002 alt) — use book or entry.

        Fast path: trust exchange avgPrice when it is already present and sane vs entry
        (skips an extra bookTicker round-trip on the close hot path).
        """
        sym = symbol.upper()
        side_u = exit_side.upper()
        if fill > 0 and entry and entry > 0 and abs(fill - entry) / max(entry, 1e-12) <= 50:
            return fill

        tick = self.book_ticker(sym)
        book = 0.0
        if tick:
            book = float(tick.get("ask") if side_u == "BUY" else tick.get("bid") or 0)
        if fill <= 0:
            if book > 0:
                return book
            return float(entry or 0)
        if book > 0 and abs(fill - book) / max(book, 1e-12) > 0.5:
            log.warning(
                "sanitize_fill_price %s %s fill=%s book=%s entry=%s",
                sym,
                side_u,
                fill,
                book,
                entry,
            )
            return book
        if entry and entry > 0 and abs(fill - entry) / max(entry, 1e-12) > 50:
            if book > 0:
                return book
            return float(entry)
        return fill

    def _finalize_close_pnl(
        self,
        symbol: str,
        pos_side: str,
        entry: float,
        fill: float,
        qty: float,
        rpnl: float,
        quote_qty: float = 0.0,
    ) -> float:
        """Use exchange realized PnL when sane; else recompute from entry/fill."""
        from deal_pnl import is_phantom_pnl

        notional = quote_qty if quote_qty > 0 else qty * fill
        if not is_phantom_pnl(rpnl, qty, fill, notional):
            return rpnl
        est = self._estimate_close_pnl(pos_side, entry, fill, qty)
        log.warning(
            "phantom close pnl %s pos=%s entry=%s fill=%s qty=%s reported=%s est=%s",
            symbol,
            pos_side,
            entry,
            fill,
            qty,
            rpnl,
            est,
        )
        return est

    def ensure_exchange_leverage(self, symbol: str, leverage: int | None = None) -> bool:
        """Set symbol leverage on Binance (primary Short 5x / recovery Longs 10x)."""
        from leverage_policy import ALLOWED_LEVERAGES, SHORT_LEVERAGE

        target = int(leverage if leverage is not None else SHORT_LEVERAGE)
        if target not in ALLOWED_LEVERAGES:
            target = SHORT_LEVERAGE
        sym = symbol.upper()
        if self.cfg.paper:
            self.cfg.leverage = target
            return True
        if not self.cfg.api_key:
            return False
        blocked_at = float(self._leverage_fail_cache.get((sym, "reduce_blocked")) or 0.0)
        # A recent "cannot reduce" must not count as success. The old 300s
        # early return True let the next short open while the exchange was still 10x.
        if self.is_symbol_prepared(sym, target) and time.time() - blocked_at >= 300.0:
            key = (sym, target, "ISOLATED")
            ts = float(self._prepared_cache.get(key) or 0.0)
            age = time.time() - ts
            # Sep quiet rein: once prepared, trust 5 minutes — every-minute reconfirm burned weight.
            if age < 300.0:
                self.cfg.leverage = target
                self.cfg.symbol = sym
                return True
            confirmed = self._exchange_leverage_or_none(sym)
            if confirmed == target:
                self.cfg.leverage = target
                self.cfg.symbol = sym
                self._prepared_cache[key] = time.time()
                return True
            if confirmed is None:
                # Testnet never reads positionRisk. Drop cache and re-POST below
                # when the symbol is flat — do not abort every short.
                self._prepared_cache.pop(key, None)
            else:
                log.warning(
                    "prepared cache stale %s: exchange=%sx wanted=%sx — re-set",
                    sym,
                    confirmed,
                    target,
                )
                self._prepared_cache.pop(key, None)
        current = self._exchange_leverage_or_none(sym)
        if current is None:
            if self.rest_ban_left() > 0:
                self._log_leverage_unconfirmed(sym, f"ensure_exchange_leverage {sym} unconfirmed — 418 ban")
                return False
            if self._sticky_symbol_has_open_volume(sym):
                self._log_leverage_unconfirmed(
                    sym,
                    f"ensure_exchange_leverage {sym} unconfirmed with open legs — fail closed",
                )
                return False
            # Flat / never-seen: POST target. Trust the write. Never invent 5x.
        elif current == target:
            self.cfg.leverage = target
            self._prepared_cache[(sym, target, "ISOLATED")] = time.time()
            self._leverage_fail_cache.pop((sym, "reduce_blocked"), None)
            return True
        # Isolated + open position: Binance rejects leverage reductions.
        # Fail closed — callers must not open, and the naked-short lock must flatten.
        if current is not None and current > target:
            try:
                open_legs = [
                    p
                    for p in self.positions(sym, force=True, bypass_rest_cool=True)
                    if float(p.get("volume") or 0) > 1e-12
                ]
            except PositionsUnavailable:
                log.warning(
                    "ensure_exchange_leverage %s book unconfirmed at %sx — not treating as %sx",
                    sym,
                    current,
                    target,
                )
                return False
            if open_legs:
                self._leverage_fail_cache[(sym, "reduce_blocked")] = time.time()
                self.cfg.leverage = current
                log.info(
                    "exchange leverage %s stays %sx (cannot reduce to %sx with open position)",
                    sym,
                    current,
                    target,
                )
                return False
        try:
            data = self._request(
                "POST",
                "/fapi/v1/leverage",
                {"symbol": sym, "leverage": target},
                signed=True,
            )
        except RuntimeError as e:
            msg = str(e)
            if "Leverage reduction is not supported" in msg or "-2027" in msg or "-4141" in msg:
                self._leverage_fail_cache[(sym, "reduce_blocked")] = time.time()
                self.cfg.leverage = int(current or 0)
                log.info(
                    "exchange leverage %s keep %sx — reduction blocked with open position",
                    sym,
                    current,
                )
                return False
            log.warning("ensure_exchange_leverage %s: %s", sym, e)
            return False
        wrote = 0
        if isinstance(data, dict):
            try:
                wrote = int(float(data.get("leverage") or 0))
            except (TypeError, ValueError):
                wrote = 0
        if wrote != target:
            # Testnet cannot read leverage back. The POST body is the confirmation.
            readback = None if bool(getattr(self.cfg, "testnet", False)) else self._exchange_leverage_or_none(sym)
            if readback != target:
                log.warning(
                    "ensure_exchange_leverage %s write=%s readback=%s wanted=%s",
                    sym,
                    wrote,
                    readback,
                    target,
                )
                if readback and readback > target:
                    self._leverage_fail_cache[(sym, "reduce_blocked")] = time.time()
                return False
        self.cfg.leverage = target
        self.cfg.symbol = sym
        self._prepared_cache = {k: v for k, v in self._prepared_cache.items() if k[0] != sym}
        self._prepared_cache[(sym, target, "ISOLATED")] = time.time()
        self._leverage_fail_cache.pop((sym, "reduce_blocked"), None)
        log.info("exchange leverage %s set %sx -> %sx", sym, current, target)
        return True

    def invalidate_positions_cache(self) -> None:
        # Drop TTL cache only — keep last-good so UI does not flash FLAT on cool/WS events.
        self._positions_cache = None
        self._positions_cache_ts = 0.0

    def apply_symbol_positions_snapshot(self, symbol: str, legs: list[dict[str, Any]]) -> None:
        """Merge a forced symbol snapshot into sticky last-good (including empty = flat)."""
        sym_u = str(symbol or "").upper()
        if not sym_u:
            return
        legs = list(legs or [])
        kept = [p for p in self._last_good_positions if str(p.get("symbol") or "").upper() != sym_u]
        self._last_good_positions = kept + legs
        self._last_good_positions_ts = time.time()
        if self._positions_cache is not None:
            self._positions_cache = [
                p for p in self._positions_cache if str(p.get("symbol") or "").upper() != sym_u
            ] + legs
            self._positions_cache_ts = time.time()
        else:
            self._positions_cache = None
            self._positions_cache_ts = 0.0

    def _fresh_book(self, symbol: str | None) -> list[dict[str, Any]] | None:
        """Full-book positionRisk < share window old with no order sent since — safe to share."""
        ts = getattr(self, "_book_fresh_ts", 0.0)
        if ts <= 0:
            return None
        book = list(getattr(self, "_book_fresh", None) or [])
        share = POSITIONS_SHARE_FLAT_S if not book else POSITIONS_SHARE_S
        if time.monotonic() - ts > share:
            return None
        if symbol is None:
            return book
        sym_u = symbol.upper()
        return [p for p in book if str(p.get("symbol") or "").upper() == sym_u]

    def _invalidate_fresh_book(self) -> None:
        self._order_epoch = getattr(self, "_order_epoch", 0) + 1
        self._book_fresh_ts = 0.0
        # Post-order confirm must be allowed to refresh once (weight pause still binds).
        self._last_full_book_mono = 0.0
        self._account_book_mono = 0.0

    def positions(self, symbol: str | None = None, *, force: bool = False, bypass_rest_cool: bool = False) -> list[dict[str, Any]]:
        if self.cfg.paper:
            from paper_simulator import paper_store

            return paper_store.positions(symbol)
        if not self.cfg.api_key or not self.cfg.api_secret:
            return []
        fresh = self._fresh_book(symbol)
        if fresh is not None:
            return fresh
        lock = getattr(self, "_positions_flight", None)
        if lock is None:
            lock = self._positions_flight = threading.Lock()
        # Single-flight: concurrent callers (scanner, reconcile, snapshot, gates) share one read
        # instead of each firing positionRisk the instant a cool expires (418 herd).
        got = lock.acquire(timeout=12.0)
        try:
            fresh = self._fresh_book(symbol)
            if fresh is not None:
                return fresh
            return self._positions_live(symbol, force=force, bypass_rest_cool=bypass_rest_cool)
        finally:
            if got:
                lock.release()

    def _positions_live(self, symbol: str | None, *, force: bool, bypass_rest_cool: bool) -> list[dict[str, Any]]:
        now = time.time()
        if (
            not force
            and symbol is None
            and self._positions_cache is not None
            and now - self._positions_cache_ts < self._positions_cache_ttl
        ):
            return list(self._positions_cache)
        # force=True during REST/weight cool: uncertain book — never pretend flat.
        # A close already in progress may still read one symbol (see _raise_if_weight_cooling).
        close_read = self._in_close_path()
        if force and not bypass_rest_cool and not close_read and self.rest_cooling_left() > 0.05:
            raise PositionsUnavailable(
                f"REST cooling ({self._rest_cool_reason or 'rate'}) "
                f"{self.rest_cooling_left():.0f}s — positions unconfirmed"
            )
        weight_left = self._weight_pause_left()
        if force and not bypass_rest_cool and not close_read and weight_left > 0.05:
            raise PositionsUnavailable(
                f"REST cooling (weight) {weight_left:.0f}s — positions unconfirmed"
            )
        # Full-book positionRisk is a testnet HARD/418 bomb — use account book (weight ~5).
        if symbol is None and not self._full_book_rest_allowed(bypass_rest_cool=bypass_rest_cool):
            return self._positions_from_account_book(force=force, bypass_rest_cool=bypass_rest_cool)
        # Testnet: even symbol-scoped positionRisk re-armed HARD in live logs — stay on account/sticky
        # except close-path confirms (bypass / closing_book).
        if (
            symbol
            and bool(getattr(self.cfg, "testnet", False))
            and not bypass_rest_cool
            and not close_read
        ):
            sticky = self._sticky_positions(symbol)
            if sticky is not None:
                return sticky
            book = self._positions_from_account_book(force=force, bypass_rest_cool=bypass_rest_cool)
            sym_u = symbol.upper()
            return [p for p in book if str(p.get("symbol") or "").upper() == sym_u]
        try:
            params: dict[str, Any] = {}
            if symbol:
                params["symbol"] = symbol.upper()
            self._book_epoch_at_send = getattr(self, "_order_epoch", 0)
            data = self._request(
                "GET",
                "/fapi/v2/positionRisk",
                params or None,
                signed=True,
                bypass_rest_cool=bypass_rest_cool,
            )
        except PositionsUnavailable:
            raise
        except Exception as e:
            # force=True must never invent open legs from sticky (ghost → 10x cascade),
            # AND must never invent flat from 429/cool (false SHORT_GONE / orphan chase).
            msg = str(e)
            now_m = time.monotonic()
            last_w = float(getattr(self, "_positions_warn_mono", 0.0) or 0.0)
            if now_m - last_w >= 10.0:
                self._positions_warn_mono = now_m
                if force:
                    log.warning("positions: %s (unavailable — not empty)", msg)
                else:
                    log.warning("positions: %s (serving UI sticky)", msg)
            if force:
                raise PositionsUnavailable(msg) from e
            if symbol is None:
                if self._positions_cache is not None:
                    return list(self._positions_cache)
                if self._last_good_positions:
                    return list(self._last_good_positions)
            elif self._last_good_positions:
                sym_u = symbol.upper()
                return [p for p in self._last_good_positions if str(p.get("symbol") or "").upper() == sym_u]
            return []
        if not isinstance(data, list):
            data = [data] if data else []
        out = self._rows_to_position_legs(data)
        if symbol is None:
            self._positions_cache = out
            self._positions_cache_ts = now
            self._last_good_positions = list(out)
            self._last_good_positions_ts = now
            self._last_full_book_mono = time.monotonic()
            if getattr(self, "_book_epoch_at_send", -1) == getattr(self, "_order_epoch", 0):
                self._book_fresh = list(out)
                self._book_fresh_ts = time.monotonic()
        else:
            # Force/per-symbol fetches must update sticky last-good or closed legs resurrect.
            self.apply_symbol_positions_snapshot(symbol, out)
        return out

    def has_open_position(self, symbol: str | None = None, *, fresh: bool = False) -> bool:
        if fresh and symbol:
            # Symbol-scoped read (weight 5): the cached book lags a fill by a moment.
            return len(self.positions(symbol, force=True, bypass_rest_cool=True)) > 0
        return len(self.positions(symbol)) > 0

    def open_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        """Resting orders incl. Algo-service triggers (TP/SL live there now), in classic shape."""
        sym = (symbol or self.cfg.symbol).upper()
        rows = list(self._request("GET", "/fapi/v1/openOrders", {"symbol": sym}, signed=True) or [])
        return rows + self.open_algo_orders(sym)

    def open_algo_orders(self, symbol: str) -> list[dict[str, Any]]:
        sym = symbol.upper()
        # Raise on failure: an empty list would read as "no TP on the exchange".
        raw = self._request("GET", "/fapi/v1/openAlgoOrders", {"symbol": sym}, signed=True) or []
        if isinstance(raw, dict):
            raw = raw.get("orders") or raw.get("rows") or []
        out = []
        for o in raw:
            out.append({
                "orderId": o.get("algoId"),
                "clientOrderId": o.get("clientAlgoId"),
                "symbol": o.get("symbol"),
                "type": o.get("orderType") or o.get("type"),
                "side": o.get("side"),
                "positionSide": o.get("positionSide"),
                "stopPrice": o.get("triggerPrice"),
                "price": o.get("price"),
                "origQty": o.get("quantity"),
                "closePosition": o.get("closePosition"),
                "reduceOnly": o.get("reduceOnly"),
                "status": o.get("algoStatus"),
                "time": o.get("createTime"),
                "algo": True,
            })
        return out

    def cancel_all_orders(self, symbol: str | None = None, *, bypass_rest_cool: bool = False) -> None:
        sym = (symbol or self.cfg.symbol).upper()
        try:
            self._request(
                "DELETE",
                "/fapi/v1/allOpenOrders",
                {"symbol": sym},
                signed=True,
                bypass_rest_cool=bypass_rest_cool,
            )
        except RuntimeError as e:
            log.warning("cancel_all: %s", e)
        # TP/SL triggers live in the Algo service — a closed position must not leave one behind.
        try:
            self._request(
                "DELETE",
                "/fapi/v1/algoOpenOrders",
                {"symbol": sym},
                signed=True,
                bypass_rest_cool=bypass_rest_cool,
            )
        except RuntimeError as e:
            log.warning("cancel_all algo: %s", e)

    def query_order_by_client_id(self, symbol: str, client_order_id: str) -> dict[str, Any] | None:
        """Look up order by clientOrderId — used after timeout to avoid double-tap."""
        if self.cfg.paper or not self.cfg.api_key:
            return None
        try:
            return self._request(
                "GET",
                "/fapi/v1/order",
                {"symbol": symbol.upper(), "origClientOrderId": client_order_id[:36]},
                signed=True,
                timeout=5.0,
            )
        except Exception as e:
            log.warning("query_order_by_client_id %s %s: %s", symbol, client_order_id, e)
            return None

    def lookup_client_order(self, symbol: str, client_order_id: str) -> tuple[str, dict[str, Any] | None]:
        """("found", order), ("absent", None), or ("unknown", None) when the read itself failed.

        "absent" only means not yet visible: a stalled request can still land after this.
        """
        if self.cfg.paper or not self.cfg.api_key:
            return "unknown", None
        try:
            order = self._request(
                "GET",
                "/fapi/v1/order",
                {"symbol": symbol.upper(), "origClientOrderId": client_order_id[:36]},
                signed=True,
                timeout=5.0,
            )
        except Exception as e:  # noqa: BLE001
            text = str(e)
            if "-2013" in text or "does not exist" in text.lower():
                return "absent", None
            log.warning("lookup_client_order %s %s: %s", symbol, client_order_id, e)
            return "unknown", None
        return ("found", order) if isinstance(order, dict) and order.get("orderId") else ("unknown", None)

    def note_user_fill(self, order: dict[str, Any]) -> None:
        """Remember a private-stream fill so a close ack with no executedQty is not a failure."""
        try:
            self._record_stream_trade(order)
        except Exception as e:
            log.debug("stream trade -> history: %s", e)
        status = str(order.get("X") or "").upper()
        if status not in ("FILLED", "PARTIALLY_FILLED"):
            return
        try:
            qty = float(order.get("z") or 0)
        except (TypeError, ValueError):
            qty = 0.0
        if qty <= 0:
            return
        row = {
            "qty": qty,
            "ts": time.time(),
            "symbol": str(order.get("s") or "").upper(),
            "status": status,
        }
        book = getattr(self, "_user_fills", None)
        if book is None:
            book = self._user_fills = {}
        cid = str(order.get("c") or "")[:36]
        oid = str(order.get("i") or "")
        if cid:
            book[cid] = row
        if oid:
            book[f"id:{oid}"] = row
        if len(book) > 200:
            oldest = sorted(book.items(), key=lambda kv: float(kv[1].get("ts") or 0))[:50]
            for key, _row in oldest:
                book.pop(key, None)

    def _record_stream_trade(self, o: dict[str, Any]) -> None:
        """Put each private-stream TRADE into the history list at once.

        History otherwise came only from /userTrades polls, which are skipped while the weight
        minute is paused — new fills (e.g. a fresh entry) stayed missing from the desk.
        """
        if str(o.get("x") or "").upper() != "TRADE":
            return
        try:
            if abs(float(o.get("rp") or 0)) > 0:
                self._calendar_dirty = True  # a close: next calendar read rebuilds from income
        except (TypeError, ValueError):
            pass
        qty = float(o.get("l") or 0)
        px = float(o.get("L") or 0)
        if qty <= 0 or px <= 0:
            return
        side = str(o.get("S") or "").upper()
        ps = str(o.get("ps") or "").upper()
        rp = float(o.get("rp") or 0)
        if ps == "SHORT":
            is_close = side == "BUY"
        elif ps == "LONG":
            is_close = side == "SELL"
        else:
            is_close = abs(rp) > 1e-12
        row = {
            "ticket": o.get("t"),
            "order_id": o.get("i"),
            "symbol": str(o.get("s") or "").upper(),
            "type": side,
            "volume": qty,
            "price": px,
            "quote_qty": qty * px,
            "profit": rp,
            "realized_pnl": rp,
            "commission": float(o.get("n") or 0) if str(o.get("N") or "USDT").upper() == "USDT" else 0.0,
            "position_side": ps,
            "time": int(o.get("T") or time.time() * 1000),
            "is_close": is_close,
            "source": "stream",
        }
        tid = str(row["ticket"] or "")
        if tid and any(str(d.get("ticket") or "") == tid for d in (self._last_good_deals or [])):
            return
        self._last_good_deals = merge_deal_rows([row], self._last_good_deals)
        self._last_good_deals_ts = time.time()
        self._note_deal_symbols([row["symbol"]])
        self._recent_deals_cache = {}
        try:
            self._persist_history_cache()
        except Exception:
            pass

    def _sticky_deals(self, lim: int, symbol: str | None = None) -> list[dict[str, Any]]:
        rows = list(self._last_good_deals or [])
        if symbol:
            su = symbol.upper()
            rows = [d for d in rows if str(d.get("symbol") or "").upper() == su]
        return rows[: max(1, int(lim))]

    def _user_fill_qty(self, client_order_id: str, *, max_age_s: float = 120.0) -> float:
        book = getattr(self, "_user_fills", None) or {}
        row = book.get(str(client_order_id or "")[:36])
        if not isinstance(row, dict):
            return 0.0
        if time.time() - float(row.get("ts") or 0) > max_age_s:
            return 0.0
        try:
            return max(0.0, float(row.get("qty") or 0))
        except (TypeError, ValueError):
            return 0.0

    def _confirmed_executed_qty(
        self,
        resp: dict[str, Any] | None,
        *,
        symbol: str,
        client_order_id: str,
    ) -> float:
        """Never invent a full-chunk fill when executedQty is missing (hidden residual)."""
        if isinstance(resp, dict):
            raw = resp.get("executedQty")
            if raw is not None and str(raw) != "":
                try:
                    qty = max(0.0, float(raw))
                except (TypeError, ValueError):
                    qty = 0.0
                if qty > 1e-12:
                    return qty
        streamed = self._user_fill_qty(client_order_id)
        if streamed <= 1e-12 and isinstance(resp, dict) and resp.get("orderId"):
            streamed = self._user_fill_qty(f"id:{resp.get('orderId')}")
        if streamed > 1e-12:
            log.info("close fill adopted from user stream %s qty=%s", client_order_id, streamed)
            return streamed
        existing = self.query_order_by_client_id(symbol, client_order_id) if client_order_id else None
        if isinstance(existing, dict):
            try:
                return max(0.0, float(existing.get("executedQty") or 0))
            except (TypeError, ValueError):
                return 0.0
        return 0.0

    def _reconcile_close_timeout(
        self,
        *,
        symbol: str,
        client_order_id: str,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """After close transport timeout: adopt ACK if live; else refuse duplicate mint."""
        existing = self.query_order_by_client_id(symbol, client_order_id)
        if not existing:
            return None, f"close_timeout_unconfirmed:{client_order_id}"
        status = str(existing.get("status") or "").upper()
        filled = 0.0
        try:
            filled = float(existing.get("executedQty") or 0)
        except (TypeError, ValueError):
            filled = 0.0
        if filled > 1e-12 or status in ("FILLED", "PARTIALLY_FILLED"):
            return existing, None
        if status in ("NEW", "PENDING_NEW"):
            return None, f"close_timeout_order_open:{client_order_id}"
        # CANCELED / EXPIRED / REJECTED — caller may mint a new cid safely.
        return None, None

    def _position_side_qty(self, symbol: str, position_side: str) -> float:
        """Live qty for one hedge side — force+bypass cool."""
        sym = symbol.upper()
        ps = position_side.upper()
        total = 0.0
        try:
            rows = self.positions(sym, force=True, bypass_rest_cool=True)
        except PositionsUnavailable:
            raise
        for p in rows:
            pos_side = str(p.get("positionSide") or "").upper()
            side = str(p.get("type") or p.get("side") or "").upper()
            vol = float(p.get("volume") or 0)
            if vol <= 1e-12:
                continue
            if ps == "LONG" and (pos_side == "LONG" or side == "BUY"):
                total += vol
            elif ps == "SHORT" and (
                pos_side == "SHORT"
                or (side == "SELL" and pos_side != "LONG")
            ):
                total += vol
        return total

    def is_hedge_mode(self) -> bool:
        """True when account uses dual-side (hedge) position mode.

        Never cache False on REST error — a false-negative omits positionSide and can
        net against a live short (one-way semantics on a hedge account).
        """
        if self.cfg.paper:
            return False
        if self._hedge_mode is not None:
            return self._hedge_mode
        try:
            data = self._request("GET", "/fapi/v1/positionSide/dual", signed=True)
            self._hedge_mode = bool(data.get("dualSidePosition"))
            return bool(self._hedge_mode)
        except RuntimeError as e:
            log.warning("positionSide/dual: %s — hedge mode unset (fail closed)", e)
            return False

    def _liquidation_safe(self, side: str, entry: float, sl: float | None) -> tuple[bool, str]:
        if sl is None:
            return True, ""
        positions = self.positions()
        if not positions:
            return True, ""
        liq = float(positions[0].get("liquidationPrice") or 0)
        if liq <= 0:
            return True, ""
        if side == "BUY" and sl <= liq:
            return False, f"SL {sl} at/beyond liquidation {liq}"
        if side == "SELL" and sl >= liq:
            return False, f"SL {sl} at/beyond liquidation {liq}"
        return True, ""

    def _place_conditional(
        self,
        side: str,
        order_type: str,
        stop_price: float,
        quantity: float,
        client_id: str,
    ) -> dict[str, Any]:
        sym = self.cfg.symbol.upper()
        info = self.exchange_info()
        sp = round_to_tick(stop_price, info["tickSize"])
        qty = round_to_step(quantity, info["stepSize"])
        exit_side = "SELL" if side == "BUY" else "BUY"
        params = self._conditional_close_params(
            symbol=sym,
            exit_side=exit_side,
            order_type=order_type,
            stop_price=sp,
            quantity=qty,
            client_order_id=client_id,
            entry_side=side,
        )
        return self._post_conditional(params)

    def order_market(
        self,
        symbol: str,
        side: str,
        volume: float,
        sl: float | None = None,
        tp: float | None = None,
        magic: int = DEFAULT_MAGIC,
        client_suffix: str = "",
    ) -> dict[str, Any]:
        import time as _time

        if _truthy(os.environ.get("FORWARD_DRY_RUN")):
            return {"ok": False, "error": "FORWARD_DRY_RUN", "dry_run": True}

        if self.cfg.paper:
            from paper_simulator import paper_store

            return paper_store.order_market(symbol, side, volume, sl, tp, magic)

        side_u = side.upper()
        sym = symbol.upper()
        self.cfg.symbol = sym
        if not self.cfg.api_key:
            return {"ok": False, "error": "api_key_missing"}
        if self.has_open_position(sym):
            return {"ok": False, "error": "position_already_open"}

        tick = self.book_ticker(sym)
        if not tick:
            return {"ok": False, "error": f"no tick for {sym}"}
        intended = tick["ask"] if side_u == "BUY" else tick["bid"]
        spread_price = tick["ask"] - tick["bid"]
        info = self.exchange_info()
        pip = self.cfg.pip_size
        spread_pips = spread_price / pip if pip > 0 else 0.0
        qty = round_to_step(volume, info["stepSize"])
        qty, qty_err = self._validate_order_qty(qty, intended, info)
        if qty_err:
            return {"ok": False, "error": qty_err}

        safe, reason = self._liquidation_safe(side_u, intended, sl)
        if not safe:
            return {"ok": False, "error": reason}

        acct = self._request("GET", "/fapi/v2/account", signed=True)
        wallet = float(acct.get("totalWalletBalance") or 0)
        free = self._spendable_margin(
            wallet,
            float(acct.get("availableBalance", 0)),
            float(acct.get("totalUnrealizedProfit") or 0),
            float(acct.get("maxWithdrawAmount") or 0),
        )
        risk_usd = qty * abs(intended - (sl or intended))
        if sl and free < risk_usd * 1.5:
            return {"ok": False, "error": f"insufficient_margin free={free:.2f}"}

        self._ensure_margin_setup()
        cid = f"{CLIENT_ID_PREFIX}_{int(_time.time())}{client_suffix}"[:36]
        params = {
            "symbol": sym,
            "side": side_u,
            "type": "MARKET",
            "quantity": qty,
            "newClientOrderId": cid,
        }
        params.update(self._position_side_param(side_u))
        t0 = _time.perf_counter()
        try:
            entry_resp = self._request("POST", "/fapi/v1/order", params, signed=True)
        except RuntimeError as e:
            return {"ok": False, "error": str(e), "latency_ms": round((_time.perf_counter() - t0) * 1000, 1)}
        fill = float(entry_resp.get("avgPrice") or intended)
        slippage = abs(fill - intended)
        slippage_pips = slippage / pip if pip > 0 else 0.0

        stop_id = None
        tp_id = None
        protection_errors: list[str] = []
        if sl is not None:
            try:
                stop_resp = self._place_conditional(
                    side_u, "STOP_MARKET", float(sl), qty, f"{cid}_SL"
                )
                stop_id = stop_resp.get("orderId")
                if not stop_id:
                    protection_errors.append("STOP_MARKET returned no orderId")
            except RuntimeError as e:
                log.error("STOP_MARKET failed: %s", e)
                protection_errors.append(f"STOP_MARKET failed: {e}")
        if tp is not None:
            try:
                tp_resp = self._place_conditional(
                    side_u, "TAKE_PROFIT_MARKET", float(tp), qty, f"{cid}_TP"
                )
                tp_id = tp_resp.get("orderId")
                if not tp_id:
                    protection_errors.append("TAKE_PROFIT_MARKET returned no orderId")
            except RuntimeError as e:
                log.error("TAKE_PROFIT_MARKET failed: %s", e)
                protection_errors.append(f"TAKE_PROFIT_MARKET failed: {e}")

        latency_ms = round((_time.perf_counter() - t0) * 1000, 1)
        return {
            "ok": True,
            "symbol": sym,
            "side": side_u,
            "volume": qty,
            "intended_price": intended,
            "fill_price": fill,
            "spread_pips": round(spread_pips, 2),
            "slippage_pips": round(slippage_pips, 2),
            "latency_ms": latency_ms,
            "order": entry_resp.get("orderId"),
            "deal": entry_resp.get("orderId"),
            "stop_order": stop_id,
            "tp_order": tp_id,
            "protection_ok": len(protection_errors) == 0,
            "protection_errors": protection_errors,
            "naked_position": bool(protection_errors),
            "client_order_id": cid,
            "magic": magic,
            "broker": "binance",
        }

    def modify_stop(self, side: str, new_sl: float, quantity: float) -> bool:
        sym = self.cfg.symbol.upper()
        self.cancel_all_orders(sym)
        try:
            self._place_conditional(side, "STOP_MARKET", new_sl, quantity, f"{CLIENT_ID_PREFIX}_BE_{int(time.time())}")
            return True
        except RuntimeError:
            return False

    def _close_price_spec(self, symbol: str) -> dict[str, Any]:
        """Tick / step / price-band multipliers for a close, tolerant of missing sources."""
        sym = symbol.upper()
        spec: dict[str, Any] = {}
        try:
            spec = dict(self.get_symbol_spec(sym) or {})
        except Exception:
            spec = {}
        if not spec.get("tickSize"):
            try:
                info = self.exchange_info() or {}
                if isinstance(info, dict):
                    for k in ("tickSize", "stepSize", "minQty", "multiplierUp", "multiplierDown"):
                        if info.get(k) and not spec.get(k):
                            spec[k] = info[k]
            except Exception:
                pass
        if not spec.get("tickSize"):
            try:
                legacy = self.symbol_spec(sym) or {}
                spec.setdefault("tickSize", legacy.get("tick_size"))
                spec.setdefault("stepSize", legacy.get("step_size"))
            except Exception:
                pass
        return spec

    def _band_retry_price(
        self,
        exit_side: str,
        rejected_px: float,
        *,
        bid: float,
        ask: float,
        mark: float,
        band_min: float,
        band_max: float,
        tick: float,
    ) -> float:
        """After -4016, the safest price still on the aggressive side of the band."""
        if exit_side.upper() == "BUY":
            options = [x for x in (ask, band_max * 0.999, mark, rejected_px - tick) if x > 0]
            target = min(options) if options else 0.0
        else:
            options = [x for x in (bid, band_min * 1.001, mark, rejected_px + tick) if x > 0]
            target = max(options) if options else 0.0
        return _clamp_band_price(target, band_min=band_min, band_max=band_max, tick=tick)

    def _limit_ioc_close_leg(
        self,
        *,
        symbol: str,
        exit_side: str,
        quantity: float,
        hedge_side: str,
        entry_price: float = 0.0,
    ) -> dict[str, Any]:
        """
        Escape hatch when MARKET hits PERCENT_PRICE (-4131).

        Walks aggressive LIMIT IOC prices that are always clamped inside the exchange
        price band (mark * multiplierUp/Down), so a BUY closing a SHORT can never be
        rejected with -4016 for the whole walk. Two passes: book-anchored, then
        mark-centered after refreshing book + mark.
        """
        import time as _time

        sym = symbol.upper()
        spec = self._close_price_spec(sym)
        step = float(spec.get("stepSize") or 0.001)
        tick = float(spec.get("tickSize") or 0.0001)
        mult_up = _float_or_none(spec.get("multiplierUp"))
        mult_down = _float_or_none(spec.get("multiplierDown"))
        qty = round_to_step(float(quantity), step)
        if qty <= 0:
            return {"ok": False, "error": "invalid_quantity"}
        side = exit_side.upper()
        last_err = "limit_ioc_no_fill"
        tried: set[float] = set()
        sent = 0

        for pass_idx in range(2):
            if sent >= LIMIT_IOC_MAX_ATTEMPTS:
                break
            book = self.book_ticker(sym) or {}
            bid = float(book.get("bid") or 0)
            ask = float(book.get("ask") or 0)
            mark = self.mark_price(sym)
            candidates, band_min, band_max = build_limit_ioc_candidates(
                exit_side=side,
                bid=bid,
                ask=ask,
                mark=mark,
                tick=tick,
                multiplier_up=mult_up,
                multiplier_down=mult_down,
                mark_centered=pass_idx > 0,
            )
            if not candidates:
                last_err = "no_tick_for_limit_close"
                continue
            attempts = list(candidates)
            i = 0
            while i < len(attempts) and sent < LIMIT_IOC_MAX_ATTEMPTS:
                px = attempts[i]
                i += 1
                if px <= 0 or px in tried:
                    continue
                tried.add(px)
                sent += 1
                cid = f"{CLIENT_ID_PREFIX}_LI_{hedge_side}_{int(_time.time() * 1000)}"[:36]
                params: dict[str, Any] = {
                    "symbol": sym,
                    "side": side,
                    "type": "LIMIT",
                    "timeInForce": "IOC",
                    "quantity": qty,
                    "price": px,
                    "newClientOrderId": cid,
                }
                if hedge_side in ("LONG", "SHORT"):
                    params["positionSide"] = hedge_side
                else:
                    params["reduceOnly"] = "true"
                try:
                    resp = self._request_keepalive(
                        "POST", "/fapi/v1/order", params, signed=True, timeout=10.0
                    )
                except Exception as e:
                    last_err = str(e)
                    log.warning("limit_ioc_close %s %s px=%s: %s", sym, hedge_side, px, e)
                    if "timeout" in last_err.lower() or "timed out" in last_err.lower():
                        adopted, terr = self._reconcile_close_timeout(
                            symbol=sym, client_order_id=cid
                        )
                        if adopted is not None:
                            resp = adopted
                        elif terr:
                            return {
                                "ok": False,
                                "error": terr,
                                "close_method": "limit_ioc",
                                "retryable": True,
                            }
                        else:
                            _time.sleep(LIMIT_IOC_ATTEMPT_SLEEP_S)
                            continue
                    elif _is_price_bound_error(e):
                        safe = self._band_retry_price(
                            side,
                            px,
                            bid=bid,
                            ask=ask,
                            mark=mark,
                            band_min=band_min,
                            band_max=band_max,
                            tick=tick,
                        )
                        # Drop every remaining candidate the exchange would reject the same way.
                        if side == "BUY":
                            attempts = [p for p in attempts[i:] if p <= safe + 1e-12]
                        else:
                            attempts = [p for p in attempts[i:] if p >= safe - 1e-12]
                        if safe > 0 and safe not in tried:
                            attempts.insert(0, safe)
                        i = 0
                        _time.sleep(LIMIT_IOC_ATTEMPT_SLEEP_S)
                        continue
                    else:
                        _time.sleep(LIMIT_IOC_ATTEMPT_SLEEP_S)
                        continue
                filled = self._confirmed_executed_qty(resp, symbol=sym, client_order_id=cid)
                status = str(resp.get("status") or "").upper()
                if filled <= 0 and status not in ("FILLED", "PARTIALLY_FILLED"):
                    last_err = f"ioc_unfilled status={status}"
                    _time.sleep(LIMIT_IOC_ATTEMPT_SLEEP_S)
                    continue
                if filled <= 0:
                    last_err = "ioc_zero_executed_qty"
                    _time.sleep(LIMIT_IOC_ATTEMPT_SLEEP_S)
                    continue
                fill = float(resp.get("avgPrice") or px)
                order_id = resp.get("orderId")
                rpnl, commission = self.realized_pnl_for_order(sym, int(order_id) if order_id else None)
                if abs(rpnl) < 1e-12 and entry_price > 0:
                    pos_side = "BUY" if hedge_side == "LONG" else "SELL"
                    rpnl = self._estimate_close_pnl(pos_side, entry_price, fill, filled)
                self.invalidate_positions_cache()
                return {
                    "ok": True,
                    "symbol": sym,
                    "side": "BUY" if hedge_side == "LONG" else "SELL",
                    "exit_side": side,
                    "position_side": hedge_side,
                    "volume": filled,
                    "fill_price": fill,
                    "entry_price": entry_price,
                    "profit": rpnl,
                    "realized_pnl": rpnl,
                    "commission": commission,
                    "order": order_id,
                    "close_method": "limit_ioc",
                    "limit_ioc_pass": pass_idx + 1,
                }
        return {"ok": False, "error": last_err, "close_method": "limit_ioc"}

    def close_by_position_side(
        self,
        symbol: str,
        position_side: str,
        volume: float | None = None,
        *,
        _dust_retry: bool = False,
    ) -> dict[str, Any]:
        """Market-close a single hedge leg (SHORT or LONG) without touching the other side."""
        import time as _time

        if _truthy(os.environ.get("FORWARD_DRY_RUN")):
            return {"ok": False, "error": "FORWARD_DRY_RUN", "dry_run": True}

        sym = symbol.upper()
        ps = position_side.upper()
        if ps not in ("SHORT", "LONG"):
            return {"ok": False, "error": "invalid_position_side"}

        if self.cfg.paper:
            magic = 88001 if ps == "SHORT" else 88002
            return self.close_leg(sym, magic, volume)

        if not self.cfg.api_key:
            return {"ok": False, "error": "api_key_missing"}

        if self.rest_ban_left() > 0:
            return self._rest_ban_result(sym)
        self._wait_or_clear_cool_for_close()

        # PORTAL lock: never close SHORT while a LONG residual is live on the same symbol.
        # Full-pair flatten must go through close_position (LONG first).
        if ps == "SHORT":
            book = self.positions(sym, force=True, bypass_rest_cool=True)
            long_left = [
                p
                for p in book
                if str(p.get("positionSide") or "").upper() == "LONG"
                or str(p.get("type") or "").upper() == "BUY"
            ]
            if long_left:
                log.error(
                    "close_by_position_side %s abort SHORT — LONG residual %.8f (use close_position)",
                    sym,
                    float(long_left[0].get("volume") or 0),
                )
                return {
                    "ok": False,
                    "error": "long_residual_abort_short",
                    "retryable": False,
                    "long_residual": float(long_left[0].get("volume") or 0),
                }

        targets = [
            p
            for p in self.positions(sym, force=True, bypass_rest_cool=True)
            if str(p.get("positionSide") or "").upper() == ps
            or (
                ps == "SHORT"
                and str(p.get("type", "")).upper() == "SELL"
                and str(p.get("positionSide") or "SHORT").upper() != "LONG"
            )
            or (ps == "LONG" and str(p.get("type", "")).upper() == "BUY")
        ]
        if not targets:
            return {"ok": False, "error": f"no_{ps.lower()}_leg", "already_flat": True}

        # Cancel resting TP/SL first — otherwise async TP can fire after flatten.
        try:
            self.cancel_all_orders(sym, bypass_rest_cool=True)
        except Exception as e:
            log.warning("close_by_position_side cancel orders %s: %s", sym, e)

        p = targets[0]
        pos_side = str(p.get("type", "")).upper()
        hedge_side = str(p.get("positionSide") or ps).upper()
        pos_vol = float(p.get("volume", 0))
        info = self.get_symbol_spec(sym)
        step = float(info.get("marketStepSize") or info.get("stepSize") or 0.001)
        min_q = float(info.get("marketMinQty") or info.get("minQty") or 0.001)
        # Full-leg exits (volume=None) always use live exchange size to avoid dust.
        # Partial exits must NEVER bump below-min qty up to minQty — that can wipe a sibling short.
        qty_src = pos_vol if volume is None else min(float(volume), pos_vol)
        remaining = round_position_qty(qty_src, step) if volume is None else round_to_step(qty_src, step)
        if volume is None:
            if remaining < min_q:
                remaining = min_q
        elif remaining + 1e-12 < min_q:
            return {
                "ok": False,
                "error": f"qty_below_min_with_sibling_safe_cap qty={remaining} min={min_q}",
                "retryable": False,
            }
        if remaining > pos_vol + 1e-12:
            remaining = round_to_step(pos_vol, step)
        if remaining <= 0:
            return {"ok": False, "error": "invalid_quantity"}
        exit_side = "SELL" if pos_side == "BUY" else "BUY"
        t0 = _time.perf_counter()
        closed_chunks: list[dict[str, Any]] = []
        max_cell = [float(info.get("marketMaxQty") or info.get("maxQty") or 0)]
        chunk_i = 0
        entry = float(p.get("price_open") or 0)
        # MARKET_LOT_SIZE chunk — a single full-leg MARKET is what left -4005 orphans.
        while remaining > 1e-12:
            market_max = float(max_cell[0] or 0)
            chunk = remaining
            if market_max > 0 and chunk > market_max:
                chunk = round_to_step(market_max, step)
                if chunk > market_max:
                    chunk = max(min_q, round_to_step(market_max - step, step))
            if chunk < min_q:
                return {"ok": False, "error": f"chunk_below_min:{chunk}", "closed": closed_chunks}
            cid = f"{CLIENT_ID_PREFIX}_CL_{ps}_{int(_time.time() * 1000)}_{chunk_i}"[:36]
            params = self._market_close_params(
                symbol=sym,
                side=exit_side,
                quantity=chunk,
                client_order_id=cid,
                hedge_position_side=hedge_side if hedge_side in ("LONG", "SHORT") else ps,
                entry_side_for_reduce=pos_side,
            )
            try:
                resp = self._request_keepalive(
                    "POST", "/fapi/v1/order", params, signed=True, timeout=8.0, bypass_rest_cool=True
                )
            except RuntimeError as e:
                if _is_percent_price_error(e):
                    log.warning(
                        "close_by_position_side %s %s MARKET -4131 — band-clamped LIMIT IOC fallback",
                        sym,
                        ps,
                    )
                    lim = self._limit_ioc_close_leg(
                        symbol=sym,
                        exit_side=exit_side,
                        quantity=chunk,
                        hedge_side=hedge_side if hedge_side in ("LONG", "SHORT") else ps,
                        entry_price=entry,
                    )
                    if lim.get("ok"):
                        filled_lim = float(lim.get("volume") or 0)
                        if filled_lim <= 0:
                            return {
                                "ok": False,
                                "error": lim.get("error") or "ioc_zero_fill",
                                "close_method": "limit_ioc",
                                "closed": closed_chunks,
                            }
                        closed_chunks.append(lim)
                        remaining = round_to_step(max(0.0, remaining - filled_lim), step)
                        chunk_i += 1
                        continue
                    return {"ok": False, "error": lim.get("error") or str(e), "close_method": "limit_ioc", "closed": closed_chunks}
                msg = str(e)
                if "timeout" in msg.lower() or "timed out" in msg.lower():
                    adopted, terr = self._reconcile_close_timeout(symbol=sym, client_order_id=cid)
                    if adopted is not None:
                        resp = adopted
                    elif terr:
                        return {
                            "ok": False,
                            "error": terr,
                            "closed": closed_chunks,
                            "retryable": True,
                        }
                    else:
                        # Confirmed absent/canceled — safe to mint a new cid.
                        continue
                elif ("-4005" in msg or "max quantity" in msg.lower()) and chunk > min_q * 2:
                    shrunk = round_to_step(chunk * 0.5, step)
                    if shrunk >= min_q:
                        log.warning(
                            "close_by_position_side %s %s -4005 — shrink chunk %.6g -> %.6g",
                            sym,
                            ps,
                            chunk,
                            shrunk,
                        )
                        max_cell[0] = shrunk
                        continue
                    return {"ok": False, "error": msg, "closed": closed_chunks}
                elif "-2022" in msg or "reduceonly" in msg.lower():
                    left_now = self._position_side_qty(sym, ps)
                    log.info(
                        "close_by_position_side %s %s -2022 — live residual=%.8f",
                        sym,
                        ps,
                        left_now,
                    )
                    if left_now <= 1e-12:
                        remaining = 0.0
                        break
                    return {
                        "ok": False,
                        "error": "reduceonly_rejected_residual",
                        "remaining_qty": left_now,
                        "closed": closed_chunks,
                    }
                else:
                    return {"ok": False, "error": msg, "closed": closed_chunks}
            order_id = resp.get("orderId")
            fill = self._sanitize_fill_price(sym, exit_side, float(resp.get("avgPrice") or 0), entry)
            if fill <= 0:
                fill = entry
            filled_qty = self._confirmed_executed_qty(resp, symbol=sym, client_order_id=cid)
            if filled_qty <= 0:
                return {
                    "ok": False,
                    "error": "close_zero_executed_qty",
                    "closed": closed_chunks,
                    "client_order_id": cid,
                }
            rpnl, commission = self.realized_pnl_for_order(sym, int(order_id) if order_id else None)
            quote_qty = fill * filled_qty
            if abs(rpnl) < 1e-12:
                rpnl = self._estimate_close_pnl(pos_side, entry, fill, filled_qty)
            else:
                rpnl = self._finalize_close_pnl(sym, pos_side, entry, fill, filled_qty, rpnl, quote_qty)
            closed_chunks.append(
                {
                    "symbol": sym,
                    "side": pos_side,
                    "position_side": ps,
                    "volume": filled_qty,
                    "fill_price": fill,
                    "entry_price": entry,
                    "profit": rpnl,
                    "realized_pnl": rpnl,
                    "commission": commission,
                    "order": order_id,
                }
            )
            remaining = round_to_step(max(0.0, remaining - filled_qty), step)
            chunk_i += 1
            if chunk_i > 40:
                return {"ok": False, "error": "too_many_close_chunks", "closed": closed_chunks}
        self.invalidate_positions_cache()
        leg_row = dict(closed_chunks[-1]) if closed_chunks else {
            "symbol": sym,
            "side": pos_side,
            "position_side": ps,
            "volume": 0,
        }
        # One dust retry only — never recurse forever on unsellable residuals.
        if volume is None and not _dust_retry:
            left_vol = self._position_side_qty(sym, ps)
            if left_vol > 1e-12:
                log.warning("close_by_position_side %s %s leftover %.8f — retry once", sym, ps, left_vol)
                retry = self.close_by_position_side(sym, ps, None, _dust_retry=True)
                if retry.get("ok") and retry.get("closed"):
                    closed = list(closed_chunks) + list(retry.get("closed") or [])
                    latency_ms = round((_time.perf_counter() - t0) * 1000, 1)
                    out = {"ok": True, "closed": closed, **leg_row, "latency_ms": latency_ms, "broker": "binance"}
                    self.remember_close_deals(closed)
                    self.apply_symbol_positions_snapshot(sym, self.positions(sym, force=True, bypass_rest_cool=True) or [])
                    return out
                if not retry.get("ok") and retry.get("error") != f"no_{ps.lower()}_leg":
                    return {
                        "ok": False,
                        "error": retry.get("error") or "partial_close_remaining_legs",
                        "closed": closed_chunks,
                        "remaining_qty": left_vol,
                    }
        # Authoritative residual gate — never report ok while side still live.
        if volume is None:
            left_final = self._position_side_qty(sym, ps)
            latency_ms = round((_time.perf_counter() - t0) * 1000, 1)
            if left_final > 1e-12:
                out = {
                    "ok": False,
                    "error": "partial_close_remaining_legs",
                    "closed": closed_chunks or [leg_row],
                    "remaining_qty": left_final,
                    "latency_ms": latency_ms,
                    "broker": "binance",
                    **leg_row,
                }
                try:
                    self.apply_symbol_positions_snapshot(
                        sym, self.positions(sym, force=True, bypass_rest_cool=True) or []
                    )
                except Exception:
                    pass
                return out
        latency_ms = round((_time.perf_counter() - t0) * 1000, 1)
        out = {"ok": True, "closed": closed_chunks or [leg_row], **leg_row, "latency_ms": latency_ms, "broker": "binance"}
        self.remember_close_deals(out.get("closed"))
        try:
            snap = self.positions(sym, force=True, bypass_rest_cool=True) or []
            self.apply_symbol_positions_snapshot(sym, snap)
        except Exception as e:
            log.warning("close_by_position_side sticky sync %s: %s", sym, e)
        return out

    def trade_pnl_calendar(self, days: int = 400) -> dict[str, Any]:
        """
        Aggregate realized PnL by desk-local calendar day (TRADE_CALENDAR_TZ).

        Binance `/fapi/v1/income` REALIZED_PNL is the source of truth (complete account).
        Sanitized userTrades are fallback only when income is empty — never mixed in a way
        that undercounts a day after a few recent fills arrive.
        """
        from calendar_pnl import (
            aggregate_deal_days,
            aggregate_income_days,
            calendar_tz_name,
            finalize_calendar_days,
        )
        from trade_history import include_trade_time, trade_history_since_date

        since_date = trade_history_since_date()
        lim_days = max(1, min(400, int(days)))
        tz_name = calendar_tz_name()

        if self.cfg.paper:
            from paper_simulator import paper_store

            by_day = aggregate_deal_days(
                paper_store.recent_deals(500),
                include_trade_time=include_trade_time,
            )
            days_out, total = finalize_calendar_days(by_day, days=lim_days, since_date=since_date)
            out = {"ok": True, "total_pnl": total, "days": days_out, "source": "paper_deals", "tz": tz_name}
            if since_date:
                out["since"] = since_date
            return out

        if not self.cfg.api_key:
            return {"ok": False, "total_pnl": 0.0, "days": [], "tz": tz_name}

        from calendar_pnl import merge_calendar_day_buckets

        self._hydrate_history_cache_from_disk()

        sticky_map: dict[str, dict[str, float]] = {}
        sticky_tz = ""
        if isinstance(self._last_good_calendar, dict):
            sticky_tz = str(self._last_good_calendar.get("tz") or "")
            for row in self._last_good_calendar.get("days") or []:
                dk = str(row.get("date") or "")
                if not dk:
                    continue
                sticky_map[dk] = {
                    "pnl": float(row.get("pnl") or 0),
                    "trades": float(row.get("trades") or 0),
                }
        # Do not paint Nairobi buckets after the calendar moved to UTC.
        if sticky_tz and sticky_tz != tz_name:
            sticky_map = {}

        # While the weight minute is paused, hand back the UTC book we already built.
        # Waiting here made the phone time out and fall back to the partial fill list.
        cache_age = time.time() - float(getattr(self, "_last_good_calendar_ts", 0.0) or 0.0)
        # Income is a heavy endpoint; app polls + desk agents asked every minute and pushed
        # testnet into HARD weight pauses (which then blocked a manual close). Serve a fresh copy.
        ttl = float(os.environ.get("CALENDAR_CACHE_TTL_S", "120") or 120)
        if sticky_tz == tz_name and sticky_map and cache_age < ttl and not getattr(self, "_calendar_dirty", False):
            cached = dict(self._last_good_calendar or {})
            cached["ok"] = True
            cached["tz"] = tz_name
            return cached
        if (
            sticky_tz == tz_name
            and sticky_map
            and self._weight_pause_left() > 0.05
            and cache_age < 180
        ):
            cached = dict(self._last_good_calendar or {})
            cached["ok"] = True
            cached["stale"] = True
            cached["tz"] = tz_name
            return cached

        cool_left = self.rest_cooling_left()

        by_day: dict[str, dict[str, float]] = {}
        source = "income"
        income_ok = False

        try:
            since_ms = 0
            try:
                from trade_history import trade_history_since_ms

                since_ms = int(trade_history_since_ms() or 0)
            except Exception:
                since_ms = 0
            # UI calendar — paginated income; always bypass REST cool (never serve stale while trading).
            income = self._fetch_realized_income_rows(since_ms)
            try:
                fees = self._fetch_realized_income_rows(since_ms, "COMMISSION")
            except Exception as e:
                log.warning("trade_pnl_calendar commission: %s", e)
                fees = None
            by_day = aggregate_income_days(
                income or [], include_trade_time=include_trade_time, commission_rows=fees
            )
            income_ok = True
        except Exception as e:
            log.warning("trade_pnl_calendar income: %s", e)
            by_day = {}

        if not income_ok:
            source = "deals"
            # Symbol-scoped deals are incomplete — skip during REST cool; serve sticky instead.
            if cool_left <= 0.25:
                try:
                    by_day = aggregate_deal_days(
                        self.recent_deals(min(500, max(100, lim_days * 3))),
                        include_trade_time=include_trade_time,
                    )
                except Exception as e:
                    log.warning("trade_pnl_calendar deals: %s", e)
                    by_day = {}

        # A complete income read is the calendar. Sticky days are only a fallback
        # when Binance income could not be read — never blend an old timezone's days
        # into a fresh UTC book.
        if not income_ok:
            by_day = merge_calendar_day_buckets(sticky_map, by_day, fresh_wins=False)

        days_out, total = finalize_calendar_days(by_day, days=lim_days, since_date=since_date)
        out = {
            "ok": True,
            "total_pnl": total,
            "days": days_out,
            "source": source,
            "tz": tz_name,
        }
        if since_date:
            out["since"] = since_date
        if cool_left > 0.25:
            out["stale"] = True
        if income_ok or days_out:
            self._last_good_calendar = dict(out)
            self._last_good_calendar_ts = time.time()
            self._calendar_dirty = False
            self._persist_history_cache()
            return out
        if self._last_good_calendar and sticky_map:
            sticky = dict(self._last_good_calendar)
            sticky["stale"] = True
            sticky["ok"] = True
            return sticky
        return out

    @staticmethod
    def _close_spec_from_book(positions: list[dict[str, Any]]) -> dict[str, Any]:
        """Lot step taken from the live position sizes (finest one), no size cap."""
        from decimal import Decimal

        places = 0
        for p in positions:
            exp = Decimal(str(p.get("volume") or 0)).normalize().as_tuple().exponent
            places = max(places, -int(exp))
        step = float(Decimal(1).scaleb(-places))
        return {"stepSize": step, "minQty": step, "maxQty": 0, "marketMaxQty": 0}

    def close_position(self, symbol: str | None = None, volume: float | None = None) -> dict[str, Any]:
        import time as _time

        if _truthy(os.environ.get("FORWARD_DRY_RUN")):
            return {"ok": False, "error": "FORWARD_DRY_RUN", "dry_run": True}

        if self.cfg.paper:
            from paper_simulator import paper_store

            return paper_store.close_position(symbol, volume)

        sym = (symbol or self.cfg.symbol).upper()
        if self.rest_ban_left() > 0:
            return self._rest_ban_result(sym)
        self._wait_or_clear_cool_for_close()
        with self.closing_book():
            try:
                positions = self.positions(sym, force=True, bypass_rest_cool=True)
            except PositionsUnavailable as e:
                return {"ok": False, "error": "positions_unavailable", "detail": str(e)}
        if not positions:
            return {"ok": False, "error": "no_open_position"}

        if not self.cfg.api_key:
            return {"ok": False, "error": "api_key_missing"}

        # Close LONG recovery hedges FIRST, then SHORT. If a long close fails (-4005),
        # the short stays open as a hedge instead of leaving a naked orphan long.
        def _close_rank(p: dict[str, Any]) -> int:
            ps = str(p.get("positionSide") or "").upper()
            if ps == "LONG" or str(p.get("type") or "").upper() == "BUY":
                return 0
            return 1

        positions = sorted(positions, key=_close_rank)

        try:
            with self.closing_book():
                self.cancel_all_orders(sym, bypass_rest_cool=True)
        except Exception as e:
            log.warning("close_position cancel orders %s: %s", sym, e)

        try:
            info = self.get_symbol_spec(sym)
        except Exception as e:  # noqa: BLE001
            # The open size is already a valid order size: close with its own precision, never refuse.
            log.warning("close_position %s lot rules unavailable (%s) — using position size", sym, e)
            info = self._close_spec_from_book(positions)
        closed: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        t0 = _time.perf_counter()
        step = float(info.get("marketStepSize") or info.get("stepSize") or 0.001)
        min_q = float(info.get("marketMinQty") or info.get("minQty") or 0.001)
        # Mutable so -4005 can shrink the chunk ceiling mid-close.
        max_cell = [float(info.get("marketMaxQty") or info.get("maxQty") or 0)]

        def _close_one(p: dict[str, Any], *, attempt: int) -> None:
            pos_side = str(p.get("type", "")).upper()
            hedge_side = str(p.get("positionSide") or "").upper()
            pos_vol = float(p.get("volume", 0))
            # Full-pair flatten always uses each leg's own size. A shared `volume`
            # would wrongly size both LONG and SHORT to the same qty.
            qty_src = pos_vol if volume is None or len(positions) > 1 else float(volume)
            whole_leg = volume is None or len(positions) > 1
            remaining = round_position_qty(qty_src, step) if whole_leg else round_to_step(qty_src, step)
            if remaining < min_q:
                remaining = min_q
            if remaining > pos_vol + 1e-12:
                remaining = round_to_step(pos_vol, step)
            if remaining <= 0:
                errors.append({"position_side": hedge_side or pos_side, "error": "invalid_quantity"})
                return
            exit_side = "SELL" if pos_side == "BUY" else "BUY"
            side_tag = hedge_side if hedge_side in ("LONG", "SHORT") else pos_side or "X"
            chunk_i = 0
            # MARKET_LOT_SIZE can be far below LOT_SIZE (PORTAL testnet max=30k). Chunk or -4005
            # leaves orphan longs after RESCUE closes the short first.
            while remaining > 1e-12:
                market_max = float(max_cell[0] or 0)
                chunk = remaining
                if market_max > 0 and chunk > market_max:
                    chunk = round_to_step(market_max, step)
                    if chunk > market_max:
                        chunk = max(min_q, round_to_step(market_max - step, step))
                if chunk < min_q:
                    errors.append({"position_side": side_tag, "error": f"chunk_below_min:{chunk}"})
                    return
                cid = f"{CLIENT_ID_PREFIX}_CLS_{side_tag}_{int(_time.time() * 1000)}_{attempt}_{chunk_i}"[:36]
                params = self._market_close_params(
                    symbol=sym,
                    side=exit_side,
                    quantity=chunk,
                    client_order_id=cid,
                    hedge_position_side=hedge_side if hedge_side in ("LONG", "SHORT") else None,
                    entry_side_for_reduce=pos_side,
                )
                try:
                    resp = self._request_keepalive(
                        "POST", "/fapi/v1/order", params, signed=True, timeout=8.0, bypass_rest_cool=True
                    )
                except RuntimeError as e:
                    if _is_percent_price_error(e):
                        log.warning(
                            "close_position %s %s MARKET -4131 — band-clamped LIMIT IOC fallback",
                            sym,
                            side_tag,
                        )
                        lim = self._limit_ioc_close_leg(
                            symbol=sym,
                            exit_side=exit_side,
                            quantity=chunk,
                            hedge_side=hedge_side if hedge_side in ("LONG", "SHORT") else side_tag,
                            entry_price=float(p.get("price_open") or 0),
                        )
                        if lim.get("ok"):
                            filled_lim = float(lim.get("volume") or 0)
                            if filled_lim <= 0:
                                errors.append({"position_side": side_tag, "error": "ioc_zero_fill"})
                                return
                            closed.append(lim)
                            remaining = round_to_step(max(0.0, remaining - filled_lim), step)
                            chunk_i += 1
                            continue
                        errors.append({"position_side": side_tag, "error": lim.get("error") or str(e)})
                        return
                    msg = str(e)
                    if "timeout" in msg.lower() or "timed out" in msg.lower():
                        adopted, terr = self._reconcile_close_timeout(symbol=sym, client_order_id=cid)
                        if adopted is not None:
                            resp = adopted
                        elif terr:
                            errors.append({"position_side": side_tag, "error": terr})
                            log.warning("close_position %s %s timeout reconcile: %s", sym, side_tag, terr)
                            return
                        else:
                            continue
                    elif ("-4005" in msg or "max quantity" in msg.lower()) and chunk > min_q * 2:
                        shrunk = round_to_step(chunk * 0.5, step)
                        if shrunk >= min_q:
                            log.warning(
                                "close_position %s %s -4005 — shrink chunk %.6g -> %.6g",
                                sym,
                                side_tag,
                                chunk,
                                shrunk,
                            )
                            max_cell[0] = shrunk
                            continue
                        errors.append({"position_side": side_tag, "error": msg})
                        log.warning("close_position %s %s failed: %s", sym, side_tag, e)
                        return
                    elif "-2022" in msg or "reduceonly" in msg.lower():
                        ps_check = hedge_side if hedge_side in ("LONG", "SHORT") else (
                            "LONG" if pos_side == "BUY" else "SHORT"
                        )
                        left_now = self._position_side_qty(sym, ps_check)
                        log.info(
                            "close_position %s %s -2022 — live residual=%.8f",
                            sym,
                            side_tag,
                            left_now,
                        )
                        if left_now <= 1e-12:
                            remaining = 0.0
                            return
                        errors.append(
                            {
                                "position_side": side_tag,
                                "error": "reduceonly_rejected_residual",
                            }
                        )
                        return
                    else:
                        errors.append({"position_side": side_tag, "error": msg})
                        log.warning("close_position %s %s failed: %s", sym, side_tag, e)
                        return
                order_id = resp.get("orderId")
                entry = float(p.get("price_open") or 0)
                fill = self._sanitize_fill_price(sym, exit_side, float(resp.get("avgPrice") or 0), entry)
                if fill <= 0:
                    fill = float(p.get("price_open") or 0)
                filled_qty = self._confirmed_executed_qty(resp, symbol=sym, client_order_id=cid)
                if filled_qty <= 0:
                    errors.append({"position_side": side_tag, "error": "close_zero_executed_qty"})
                    return
                rpnl, commission = self.realized_pnl_for_order(sym, int(order_id) if order_id else None)
                quote_qty = fill * filled_qty
                if abs(rpnl) < 1e-12:
                    rpnl = self._estimate_close_pnl(pos_side, entry, fill, filled_qty)
                else:
                    rpnl = self._finalize_close_pnl(sym, pos_side, entry, fill, filled_qty, rpnl, quote_qty)
                closed.append(
                    {
                        "symbol": sym,
                        "side": pos_side,
                        "exit_side": exit_side,
                        "position_side": hedge_side or None,
                        "volume": filled_qty,
                        "fill_price": fill,
                        "entry_price": entry,
                        "profit": rpnl,
                        "realized_pnl": rpnl,
                        "commission": commission,
                        "order": order_id,
                    }
                )
                remaining = round_to_step(max(0.0, remaining - filled_qty), step)
                chunk_i += 1
                if chunk_i > 40:
                    errors.append({"position_side": side_tag, "error": "too_many_close_chunks"})
                    return
            if chunk_i > 1:
                log.info("close_position %s %s closed in %s market chunks", sym, side_tag, chunk_i)

        for i, p in enumerate(positions):
            _close_one(p, attempt=i)
            # Never close SHORT if a LONG hedge residual remains — PORTAL orphan class.
            is_long = (
                str(p.get("positionSide") or "").upper() == "LONG"
                or str(p.get("type") or "").upper() == "BUY"
            )
            if is_long:
                still = self.positions(sym, force=True, bypass_rest_cool=True)
                long_left = [
                    x
                    for x in still
                    if str(x.get("positionSide") or "").upper() == "LONG"
                    or str(x.get("type") or "").upper() == "BUY"
                ]
                if long_left:
                    log.error(
                        "close_position %s abort SHORT — LONG residual %.8f after hedge close attempt",
                        sym,
                        float(long_left[0].get("volume") or 0),
                    )
                    errors.append({"position_side": "LONG", "error": "long_residual_abort_short"})
                    break

        # Second pass: close any remaining hedge legs (first pass may have partially failed).
        leftover = self.positions(sym, force=True, bypass_rest_cool=True)
        if leftover:
            leftover = sorted(leftover, key=_close_rank)
            log.warning("close_position %s retrying %s leftover leg(s)", sym, len(leftover))
            try:
                self.cancel_all_orders(sym, bypass_rest_cool=True)
            except Exception:
                pass
            for j, p in enumerate(leftover):
                _close_one(p, attempt=100 + j)
                is_long = (
                    str(p.get("positionSide") or "").upper() == "LONG"
                    or str(p.get("type") or "").upper() == "BUY"
                )
                if is_long:
                    still = self.positions(sym, force=True, bypass_rest_cool=True)
                    long_left = [
                        x
                        for x in still
                        if str(x.get("positionSide") or "").upper() == "LONG"
                        or str(x.get("type") or "").upper() == "BUY"
                    ]
                    if long_left:
                        log.error(
                            "close_position %s abort SHORT on retry — LONG residual remains",
                            sym,
                        )
                        errors.append({"position_side": "LONG", "error": "long_residual_abort_short"})
                        break

        # The leftover read above already ran after every close order: when it was flat,
        # re-reading the same book is a wasted ~300 ms round trip on a manual close.
        remaining = self.positions(sym, force=True, bypass_rest_cool=True) if leftover else []
        latency_ms = round((_time.perf_counter() - t0) * 1000, 1)
        self.invalidate_positions_cache()
        ok = len(remaining) == 0 and len(closed) > 0
        out: dict[str, Any] = {
            "ok": ok,
            "closed": closed,
            "latency_ms": latency_ms,
            "broker": "binance",
        }
        if errors:
            out["errors"] = errors
        if remaining:
            out["error"] = "partial_close_remaining_legs"
            out["remaining"] = [
                {
                    "position_side": p.get("positionSide"),
                    "type": p.get("type"),
                    "volume": p.get("volume"),
                }
                for p in remaining
            ]
        elif not closed:
            out["error"] = (errors[0]["error"] if errors else "close_failed")
        if closed:
            self.remember_close_deals(closed)
        try:
            self.apply_symbol_positions_snapshot(sym, remaining or [])
        except Exception as e:
            log.warning('close_position sticky sync %s: %s', sym, e)
        return out

    def close_all_positions(self) -> dict[str, Any]:
        """Market-close every open position across all symbols (LIMIT IOC escalate on -4131)."""
        if _truthy(os.environ.get("FORWARD_DRY_RUN")):
            return {"ok": False, "error": "FORWARD_DRY_RUN", "dry_run": True}
        if self.cfg.paper:
            from paper_simulator import paper_store

            return paper_store.close_all_positions()
        all_closed: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        total_latency = 0.0
        symbols: list[str] = []
        if self.rest_ban_left() > 0:
            return self._rest_ban_result("")
        self._wait_or_clear_cool_for_close()
        # Multi-pass: MARKET(+IOC) per symbol, then retry leftovers after brief settle.
        for attempt in range(3):
            with self.closing_book():
                positions = self.positions(force=True, bypass_rest_cool=True)
            if not positions:
                break
            symbols = sorted({str(p.get("symbol") or "").upper() for p in positions if p.get("symbol")})
            for sym in symbols:
                r = self.close_position(sym, None)
                if r.get("ok"):
                    all_closed.extend(r.get("closed") or [])
                    total_latency += float(r.get("latency_ms") or 0)
                else:
                    err = str(r.get("error") or "close_failed")
                    # Keep last error per symbol; continue retries.
                    errors = [e for e in errors if e.get("symbol") != sym]
                    errors.append({"symbol": sym, "error": err})
            leftover = self.positions(force=True, bypass_rest_cool=True)
            if not leftover:
                errors = []
                break
            if attempt < 2:
                time.sleep(1.2)
        self.invalidate_positions_cache()
        with self.closing_book():
            remaining = self.positions(force=True, bypass_rest_cool=True)
        # Flat book ⇒ kill sticky floating so status cannot paint a ghost UPNL.
        if not remaining and self._last_good_account:
            flat_acct = dict(self._last_good_account)
            flat_acct["profit"] = 0.0
            flat_acct["equity"] = float(flat_acct.get("balance") or flat_acct.get("equity") or 0.0)
            flat_acct.pop("stale", None)
            flat_acct.pop("warning", None)
            self._remember_account(flat_acct)
        return {
            "ok": len(remaining) == 0,
            "closed": all_closed,
            "symbols": symbols,
            "latency_ms": round(total_latency, 1),
            "errors": errors or None,
            "remaining": [
                {"symbol": p.get("symbol"), "position_side": p.get("positionSide"), "volume": p.get("volume")}
                for p in remaining
            ]
            if remaining
            else None,
            "broker": "binance",
        }

    def _ticker_24h_bundle(self) -> tuple[dict[str, float], dict[str, float]]:
        """One /ticker/24hr → pct + quote volume (avoid double REST every refresh)."""
        cached = getattr(self, "_ticker_24h_cache", None) or {}
        if cached and time.time() - float(cached.get("ts") or 0) < 40.0:
            return dict(cached.get("pct") or {}), dict(cached.get("vol") or {})
        # Testnet quoteVolume is inflated, which left the $10M floor inert. Mainnet is the real
        # liquidity figure, and a foreign-host read spends no testnet weight.
        base_url = MAINNET if bool(getattr(self.cfg, "testnet", False)) else None
        try:
            data = self._request("GET", "/fapi/v1/ticker/24hr", timeout=25.0, base_url=base_url)
        except Exception as e:
            # Empty, not the old cache: the scanner would stamp old figures as fresh.
            log.warning("ticker_24h_bundle: %s", e)
            return {}, {}
        pct: dict[str, float] = {}
        vol: dict[str, float] = {}
        if isinstance(data, list):
            for row in data:
                if not isinstance(row, dict):
                    continue
                sym = str(row.get("symbol") or "").upper()
                if not sym.endswith("USDT"):
                    continue
                try:
                    pct[sym] = float(row.get("priceChangePercent") or 0)
                except (TypeError, ValueError):
                    pass
                try:
                    vol[sym] = float(row.get("quoteVolume") or row.get("volume") or 0)
                except (TypeError, ValueError):
                    pass
        self._ticker_24h_cache = {"ts": time.time(), "pct": pct, "vol": vol}
        return pct, vol

    def ticker_24h_map(self) -> dict[str, float]:
        """USDT-M 24h percent map — fills market view when miniTicker omits P (testnet)."""
        pct, _ = self._ticker_24h_bundle()
        return pct

    def ticker_24h_volume_map(self) -> dict[str, float]:
        _, vol = self._ticker_24h_bundle()
        return vol

    def funding_rate_map(self) -> dict[str, float]:
        try:
            data = self._request("GET", "/fapi/v1/premiumIndex", timeout=25.0)
        except Exception as e:
            log.warning("funding_rate_map: %s", e)
            return {}
        out: dict[str, float] = {}
        rows = data if isinstance(data, list) else [data]
        for row in rows:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or "").upper()
            if not sym.endswith("USDT"):
                continue
            try:
                out[sym] = float(row.get("lastFundingRate") or 0)
            except (TypeError, ValueError):
                continue
        return out

    def list_usdt_perpetual_symbols(self) -> list[str]:
        # Prefer cached specs — raw exchangeInfo every status/recovery pass burned weight.
        try:
            cache = self.load_all_symbol_specs(force=False)
            if cache:
                out = sorted(
                    sym
                    for sym, spec in cache.items()
                    if str(sym).endswith("USDT") and str(spec.get("contractType") or "") == "PERPETUAL"
                )
                if len(out) >= 50:
                    return out
        except Exception as e:
            log.debug("list_usdt from specs cache: %s", e)
        data = self._request("GET", "/fapi/v1/exchangeInfo", timeout=45.0)
        out: list[str] = []
        for s in data.get("symbols", []):
            if (
                s.get("contractType") == "PERPETUAL"
                and s.get("quoteAsset") == "USDT"
                and s.get("status") == "TRADING"
            ):
                out.append(str(s.get("symbol", "")).upper())
        return sorted(sym for sym in out if sym)

    def prepare_symbol(self, symbol: str, leverage: int, margin_type: str = "ISOLATED") -> bool:
        """Returns False when the exchange did not confirm the leverage."""
        sym = symbol.upper()
        self.cfg.symbol = sym
        self.cfg.leverage = int(leverage)
        self.cfg.margin_type = "ISOLATED"
        self._symbol_info = None
        if self.cfg.paper:
            return True
        if not self.cfg.api_key:
            return True
        try:
            self._request(
                "POST",
                "/fapi/v1/marginType",
                {"symbol": sym, "marginType": self.cfg.margin_type},
                signed=True,
            )
        except RuntimeError as e:
            if "No need to change" not in str(e):
                log.warning("prepare_symbol marginType %s: %s", sym, e)
        try:
            self._request(
                "POST",
                "/fapi/v1/leverage",
                {"symbol": sym, "leverage": int(leverage)},
                signed=True,
            )
        except RuntimeError as e:
            log.warning("prepare_symbol leverage %s: %s", sym, e)
            return False
        return True

    def order_market_leg(
        self,
        symbol: str,
        side: str,
        volume: float,
        sl: float | None = None,
        tp: float | None = None,
        leverage: int = 5,
        magic: int = DEFAULT_MAGIC,
        leg: str = "",
    ) -> dict[str, Any]:
        """Scanner leg order — allows multiple legs per symbol (paper) or hedge legs (live)."""
        import time as _time

        if _truthy(os.environ.get("FORWARD_DRY_RUN")):
            return {"ok": False, "error": "FORWARD_DRY_RUN", "dry_run": True}

        sym = symbol.upper()
        side_u = side.upper()
        if self.cfg.paper:
            from paper_simulator import paper_store

            return paper_store.order_market_leg(sym, side_u, volume, sl, tp, magic)

        if not self.cfg.api_key:
            return {"ok": False, "error": "api_key_missing"}

        self.prepare_symbol_cached(sym, leverage, "ISOLATED")
        from leverage_policy import exchange_leverage

        exchange_lev = exchange_leverage(leg, side_u)
        tick = self.book_ticker(sym)
        if not tick:
            return {"ok": False, "error": f"no tick for {sym}"}
        intended = tick["ask"] if side_u == "BUY" else tick["bid"]
        info = self.get_symbol_spec(sym)
        qty = round_to_step(volume, info["stepSize"])
        qty, qty_err = self._validate_order_qty(qty, intended, info)
        if qty_err:
            return {"ok": False, "error": qty_err}

        if self.cfg.api_key and not self.cfg.paper:
            try:
                acct = self._request("GET", "/fapi/v2/account", signed=True)
                wallet = float(acct.get("totalWalletBalance") or 0)
                free = self._spendable_margin(
                    wallet,
                    float(acct.get("availableBalance", 0)),
                    float(acct.get("totalUnrealizedProfit") or 0),
                    float(acct.get("maxWithdrawAmount") or 0),
                )
                notional = qty * intended
                if free < notional / max(exchange_lev, 1) * 1.1:
                    return {"ok": False, "error": f"insufficient_margin free={free:.2f}"}
            except Exception as e:
                log.warning("order_market_leg margin check: %s", e)

        cid = f"{CLIENT_ID_PREFIX}_SC_{leg or magic}_{int(_time.time())}"[:36]
        order_resp = self.place_market_order(
            sym,
            side_u,
            qty,
            client_order_id=cid,
            reference_price=intended,
            leverage=leverage,
            leg=leg or {88002: "LONG1", 88003: "LONG2"}.get(int(magic), "SHORT"),
        )
        if not order_resp.get("ok"):
            return {
                "ok": False,
                "error": order_resp.get("error"),
                "latency_ms": order_resp.get("latency_ms"),
            }
        fill = float(order_resp.get("fill_price") or intended)
        if tp is not None:
            try:
                tp_resp = self.place_tp_market(sym, side_u, float(tp), qty, client_id=f"{cid}_TP")
                if not tp_resp.get("ok"):
                    log.warning("scanner TP %s: %s", sym, tp_resp.get("error"))
            except RuntimeError as e:
                log.warning("scanner TP %s: %s", sym, e)
        return {
            "ok": True,
            "symbol": sym,
            "side": side_u,
            "volume": qty,
            "intended_price": intended,
            "fill_price": fill,
            "latency_ms": order_resp.get("latency_ms"),
            "order": order_resp.get("order_id"),
            "magic": magic,
            "leg": leg,
            "broker": "binance",
        }

    def close_leg(self, symbol: str, magic: int, volume: float | None = None) -> dict[str, Any]:
        if self.cfg.paper:
            from paper_simulator import paper_store

            return paper_store.close_leg(symbol, magic, volume)
        sym = symbol.upper()
        qty = float(volume or 0)
        if qty <= 0:
            pos = self.positions(sym)
            if not pos:
                return {"ok": False, "error": "no_position"}
            qty = float(pos[0].get("volume", 0))
        if qty <= 0:
            return {"ok": False, "error": "invalid_volume"}

        sides = close_leg_sides(magic)
        if sides is None:
            return self.close_position(sym, qty)
        close_side, hedge_side = sides

        tick = self.book_ticker(sym)
        if not tick:
            return {"ok": False, "error": f"no tick for {sym}"}
        info = self.symbol_spec(sym)
        qty = round_to_step(qty, info["stepSize"])
        qty, qty_err = self._validate_order_qty(qty, tick["bid"], info)
        if qty_err:
            return {"ok": False, "error": qty_err}

        import time as _time

        params = self._market_close_params(
            symbol=sym,
            side=close_side,
            quantity=qty,
            client_order_id=f"{CLIENT_ID_PREFIX}_CL_{magic_i}_{int(_time.time())}",
            hedge_position_side=hedge_side,
        )
        try:
            resp = self._request_keepalive(
                "POST", "/fapi/v1/order", params, signed=True, timeout=8.0, bypass_rest_cool=True
            )
            order_id = resp.get("orderId")
            fill = float(resp.get("avgPrice") or tick["bid"])
            rpnl, commission = self.realized_pnl_for_order(sym, int(order_id) if order_id else None)
            return {
                "ok": True,
                "symbol": sym,
                "volume": qty,
                "fill_price": fill,
                "realized_pnl": rpnl,
                "profit": rpnl,
                "commission": commission,
                "order": order_id,
                "magic": magic_i,
            }
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}


def config_from_env() -> BinanceConfig:
    return BinanceConfig(
        api_key=os.environ.get("BINANCE_API_KEY", ""),
        api_secret=os.environ.get("BINANCE_API_SECRET", ""),
        testnet=_truthy(os.environ.get("BINANCE_TESTNET", "0")),
        symbol=os.environ.get("BINANCE_SYMBOL", "BTCUSDT").upper() or "BTCUSDT",
        leverage=int(os.environ.get("BINANCE_LEVERAGE", "5")),
        margin_type="ISOLATED",
        paper=_truthy(os.environ.get("BINANCE_PAPER", "0")),
        pip_size=float(
            os.environ.get("BINANCE_TICK_SIZE")
            or os.environ.get("BINANCE_PIP_SIZE", "0.1")
        ),
        be_trigger_pips=float(
            os.environ.get("BINANCE_BE_TRIGGER_TICKS")
            or os.environ.get("BINANCE_BE_TRIGGER_PIPS", "18")
        ),
        be_offset_pips=float(
            os.environ.get("BINANCE_BE_OFFSET_TICKS")
            or os.environ.get("BINANCE_BE_OFFSET_PIPS", "12")
        ),
        trail_start_pips=float(
            os.environ.get("BINANCE_TRAIL_START_TICKS")
            or os.environ.get("BINANCE_TRAIL_START_PIPS", "25")
        ),
        trail_step_pips=float(
            os.environ.get("BINANCE_TRAIL_STEP_TICKS")
            or os.environ.get("BINANCE_TRAIL_STEP_PIPS", "15")
        ),
    )
