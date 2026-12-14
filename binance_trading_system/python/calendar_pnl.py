"""
Build accurate daily realized-PnL calendar from Binance income,
with phantom-leg filtering for desk partitions.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo


def max_calendar_leg_usd() -> float:
    return float(os.environ.get("TRADE_PNL_MAX_LEG", "5000"))


def max_calendar_day_usd() -> float:
    # Allow a busy day of many legs, still within partition realism.
    return float(os.environ.get("TRADE_PNL_MAX_DAY", "20000"))


def calendar_tz_name() -> str:
    """
    Day buckets for the Performance calendar.

    Default UTC so a cell matches Binance REALIZED_PNL and the fill list.
    A Nairobi midnight was moving late-UTC closes onto the next local day
    (Oct 20 showed about -$195 instead of the exchange day near -$95).
    """
    return (os.environ.get("TRADE_CALENDAR_TZ") or "UTC").strip() or "UTC"


def _tzinfo():
    name = calendar_tz_name()
    try:
        return ZoneInfo(name), name
    except Exception:
        # Fixed UTC+3 fallback if zoneinfo data missing on some hosts.
        return timezone(timedelta(hours=3)), "UTC+3"


def day_key_from_ms(ts_ms: int) -> str:
    tz, _ = _tzinfo()
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).astimezone(tz)
    return dt.strftime("%Y-%m-%d")


def _bucket(by_day: dict[str, dict[str, Any]], key: str) -> dict[str, Any]:
    return by_day.setdefault(key, {"pnl": 0.0, "trades": 0, "gross": 0.0, "fees": 0.0, "_orders": set()})


def _close_bucket_trades(by_day: dict[str, dict[str, Any]]) -> dict[str, dict[str, float]]:
    for b in by_day.values():
        orders = b.pop("_orders", None)
        if orders is not None:
            b["trades"] = len(orders)
    return by_day


def aggregate_income_days(
    income_rows: list[dict[str, Any]],
    *,
    include_trade_time: Callable[[int], bool],
    max_leg: float | None = None,
    commission_rows: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, float]]:
    """Day buckets from REALIZED_PNL income lines (calendar day).

    pnl is net of trading fees when commission_rows are given, so a day matches the balance
    change. trades counts closing orders: one market close that sweeps 5 book levels is one
    trade, not 5.
    """
    lim = max_leg if max_leg is not None else max_calendar_leg_usd()
    by_day: dict[str, dict[str, Any]] = {}
    seen: set[tuple] = set()
    for row in income_rows or []:
        tran = row.get("tranId")
        ident = (
            tran
            if tran is not None
            else (row.get("time"), row.get("symbol"), row.get("income"), row.get("tradeId"))
        )
        if ident in seen:
            continue
        seen.add(ident)
        ts = int(row.get("time") or 0)
        if ts <= 0 or not include_trade_time(ts):
            continue
        try:
            pnl = float(row.get("income") or 0)
        except (TypeError, ValueError):
            continue
        if abs(pnl) < 1e-12:
            continue
        # Drop phantom single-leg hiccups (e.g. ~qty mistaken for USD).
        if abs(pnl) > lim:
            continue
        b = _bucket(by_day, day_key_from_ms(ts))
        b["pnl"] += pnl
        b["gross"] += pnl
        b["_orders"].add((str(row.get("symbol") or ""), ts // 1000))
    seen_fee: set[Any] = set()
    for row in commission_rows or []:
        ident = row.get("tranId") or (row.get("time"), row.get("symbol"), row.get("income"), row.get("tradeId"))
        if ident in seen_fee:
            continue
        seen_fee.add(ident)
        if str(row.get("asset") or "USDT").upper() != "USDT":
            continue
        ts = int(row.get("time") or 0)
        if ts <= 0 or not include_trade_time(ts):
            continue
        try:
            fee = float(row.get("income") or 0)  # Binance reports fees as negative income
        except (TypeError, ValueError):
            continue
        b = _bucket(by_day, day_key_from_ms(ts))
        b["pnl"] += fee
        b["fees"] += fee
    return _close_bucket_trades(by_day)


def aggregate_deal_days(
    deals: list[dict[str, Any]],
    *,
    include_trade_time: Callable[[int], bool],
    max_leg: float | None = None,
) -> dict[str, dict[str, float]]:
    """Fallback: closing fills with non-zero realized PnL (already sanitized), net of fees.

    trades counts closing orders, not fills.
    """
    lim = max_leg if max_leg is not None else max_calendar_leg_usd()
    by_day: dict[str, dict[str, Any]] = {}
    seen_fill: set[str] = set()
    for d in deals or []:
        ts = int(d.get("time") or 0)
        if ts <= 0 or not include_trade_time(ts):
            continue
        fid = str(d.get("ticket") or "")
        if fid:
            if fid in seen_fill:
                continue
            seen_fill.add(fid)
        key = day_key_from_ms(ts)
        try:
            fee = float(d.get("commission") or 0)
        except (TypeError, ValueError):
            fee = 0.0
        if fee > 0:
            b = _bucket(by_day, key)
            b["pnl"] -= fee
            b["fees"] -= fee
        try:
            pnl = float(d.get("profit") or d.get("realized_pnl") or 0)
        except (TypeError, ValueError):
            continue
        if abs(pnl) < 1e-12 or abs(pnl) > lim:
            continue
        # Prefer close fills only when flagged; otherwise allow any non-zero PnL.
        if d.get("is_close") is False:
            continue
        b = _bucket(by_day, key)
        b["pnl"] += pnl
        b["gross"] += pnl
        # No ids (old cache rows): count the fill itself rather than guess which ones belong together.
        b["_orders"].add(str(d.get("order_id") or fid or f"row{len(b['_orders'])}"))
    return _close_bucket_trades(by_day)


def merge_calendar_day_buckets(
    sticky: dict[str, dict[str, float]],
    fresh: dict[str, dict[str, float]],
    *,
    fresh_wins: bool = True,
) -> dict[str, dict[str, float]]:
    """Union day buckets — never drop sticky days when fresh poll is partial."""
    out = {k: dict(v) for k, v in (sticky or {}).items()}
    for k, v in (fresh or {}).items():
        if k not in out or fresh_wins:
            out[k] = dict(v)
    return out


def merge_calendar_day_lists(
    sticky_days: list[dict[str, Any]],
    fresh_days: list[dict[str, Any]],
    *,
    fresh_wins: bool = True,
) -> list[dict[str, Any]]:
    sticky_map = {str(d["date"]): d for d in sticky_days or [] if d.get("date")}
    fresh_map = {str(d["date"]): d for d in fresh_days or [] if d.get("date")}
    merged = merge_calendar_day_buckets(sticky_map, fresh_map, fresh_wins=fresh_wins)
    return [
        {"date": k, "pnl": round(v["pnl"], 2), "trades": int(v["trades"])}
        for k, v in sorted(merged.items())
    ]


def finalize_calendar_days(
    by_day: dict[str, dict[str, float]],
    *,
    days: int,
    since_date: str | None,
    max_day: float | None = None,
) -> tuple[list[dict[str, Any]], float]:
    day_cap = max_day if max_day is not None else max_calendar_day_usd()
    _, tz_name = _tzinfo()
    days_out = []
    for k, v in sorted(by_day.items()):
        if abs(v["pnl"]) > day_cap:
            continue
        row = {"date": k, "pnl": round(v["pnl"], 2), "trades": int(v["trades"])}
        if "gross" in v:
            row["gross"] = round(float(v.get("gross") or 0), 2)
            row["fees"] = round(float(v.get("fees") or 0), 2)
        days_out.append(row)
    # Cutoff date in the same calendar TZ.
    tz, _ = _tzinfo()
    now_local = datetime.now(tz)
    cutoff_dt = now_local - timedelta(days=max(1, int(days)))
    cutoff = cutoff_dt.strftime("%Y-%m-%d")
    if since_date and since_date > cutoff:
        cutoff = since_date
    days_out = [d for d in days_out if d["date"] >= cutoff]
    total = round(sum(d["pnl"] for d in days_out), 2)
    return days_out, total

