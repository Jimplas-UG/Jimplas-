"""Trade history fed from the private stream; floating PnL read from either field name."""
from __future__ import annotations

import os
import tempfile

os.environ.setdefault("TRADE_HISTORY_CACHE_FILE", os.path.join(tempfile.mkdtemp(), "hist.json"))

from binance_connector import BinanceConfig, BinanceConnector, merge_deal_rows  # noqa: E402


def _conn() -> BinanceConnector:
    c = BinanceConnector(BinanceConfig())
    c._last_good_deals = [
        {"ticket": 1, "order_id": 10, "symbol": "SAPIENUSDT", "type": "BUY", "time": 1000, "profit": -20.3}
    ]
    return c


def _trade(t: int, oid: int, sym: str, side: str, ps: str, rp: str = "0") -> dict:
    return {"x": "TRADE", "X": "FILLED", "s": sym, "S": side, "ps": ps, "l": "7716", "L": "0.0324",
            "rp": rp, "n": "0.125", "N": "USDT", "t": t, "i": oid, "T": 2000 + t, "c": f"cid{t}", "z": "7716"}


def test_stream_entry_appears_in_history() -> None:
    c = _conn()
    c.note_user_fill(_trade(5, 50, "MIRAUSDT", "SELL", "SHORT"))
    syms = [d["symbol"] for d in c._last_good_deals]
    assert syms[0] == "MIRAUSDT", syms
    row = c._last_good_deals[0]
    assert row["is_close"] is False and row["price"] == 0.0324 and row["commission"] == 0.125
    # same trade id twice (stream replay) is not duplicated
    c.note_user_fill(_trade(5, 50, "MIRAUSDT", "SELL", "SHORT"))
    assert sum(1 for d in c._last_good_deals if d["ticket"] == 5) == 1


def test_stream_close_is_close() -> None:
    c = _conn()
    c.note_user_fill(_trade(6, 51, "MIRAUSDT", "BUY", "SHORT", rp="-3.1"))
    row = c._last_good_deals[0]
    assert row["is_close"] is True and row["profit"] == -3.1


def test_sticky_respects_symbol() -> None:
    c = _conn()
    c.note_user_fill(_trade(5, 50, "MIRAUSDT", "SELL", "SHORT"))
    assert [d["symbol"] for d in c._sticky_deals(50, "MIRAUSDT")] == ["MIRAUSDT"]
    assert [d["symbol"] for d in c._sticky_deals(50, "SAPIENUSDT")] == ["SAPIENUSDT"]


def test_floating_from_account_field_name() -> None:
    c = _conn()
    legs = c._rows_to_position_legs(
        [{"symbol": "MIRAUSDT", "positionAmt": "-7716", "positionSide": "SHORT", "entryPrice": "0.0324",
          "unrealizedProfit": "-4.2", "leverage": "5"}]
    )
    assert legs[0]["profit"] == -4.2, legs


def _fill(t: int, qty: float, pnl: float) -> dict:
    return {"ticket": t, "order_id": 229663236, "symbol": "SAPIENUSDT", "type": "BUY", "volume": qty,
            "price": 0.0443, "profit": pnl, "position_side": "SHORT", "time": 5000, "is_close": True}


def test_multi_fill_close_keeps_every_fill() -> None:
    fills = [_fill(1, 2, -0.00658), _fill(2, 120, -0.3948), _fill(3, 113, -0.3729), _fill(4, 118, -0.3894),
             _fill(5, 5710, -18.9001)]
    placeholder = {"ticket": 229663236, "order_id": 229663236, "symbol": "SAPIENUSDT", "type": "BUY",
                   "volume": 6063, "profit": -20.06, "time": 4999, "is_close": True}
    out = merge_deal_rows([placeholder], fills, fills[:2])
    assert len(out) == 5, out
    assert abs(sum(d["profit"] for d in out) - (-20.06378)) < 1e-6
    # placeholder survives only until real fills for the order exist
    assert merge_deal_rows([placeholder]) == [placeholder]


def test_hydrate_and_remember_keep_fills() -> None:
    c = _conn()
    c._last_good_deals = []
    fills = [_fill(1, 2, -0.00658), _fill(5, 5710, -18.9001)]
    c._last_good_deals = merge_deal_rows(fills)
    c.remember_close_deals([{"symbol": "SAPIENUSDT", "position_side": "SHORT", "volume": 5712,
                             "fill_price": 0.0443, "realized_pnl": -18.9, "order": 229663236}])
    assert sorted(d["ticket"] for d in c._last_good_deals if d["symbol"] == "SAPIENUSDT") == [1, 5]


if __name__ == "__main__":
    test_multi_fill_close_keeps_every_fill()
    test_hydrate_and_remember_keep_fills()
    test_stream_entry_appears_in_history()
    test_stream_close_is_close()
    test_sticky_respects_symbol()
    test_floating_from_account_field_name()
    print("test_history_stream: ALL OK")
