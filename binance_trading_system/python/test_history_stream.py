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


def test_tp_goes_to_algo_service() -> None:
    """Binance answers -4120 for TAKE_PROFIT_MARKET on /fapi/v1/order — it must use /fapi/v1/algoOrder."""
    c = BinanceConnector(BinanceConfig())
    calls = []

    def fake(method, path, params=None, signed=False, timeout=10.0, *a, **kw):
        calls.append((method, path, dict(params or {})))
        if path == "/fapi/v1/algoOrder":
            return {"algoId": 777, "clientAlgoId": params.get("clientAlgoId"), "algoStatus": "NEW"}
        if path == "/fapi/v1/openOrders":
            return []
        if path == "/fapi/v1/openAlgoOrders":
            return [{"algoId": 777, "clientAlgoId": "x_TP", "orderType": "TAKE_PROFIT_MARKET", "side": "BUY",
                     "positionSide": "SHORT", "triggerPrice": "0.05364", "quantity": "4193", "algoStatus": "NEW",
                     "symbol": "SKYAIUSDT"}]
        return {}

    c._request = fake
    c._request_keepalive = fake
    c.get_symbol_spec = lambda sym: {"tickSize": 0.00001, "stepSize": 1.0}
    c.is_hedge_mode = lambda: True
    r = c.place_tp_market("SKYAIUSDT", "SELL", 0.053640, 4193.2, client_id="BSV32_SHORT_abc_TP")
    assert r == {"ok": True, "order_id": 777}, r
    m, path, p = calls[-1]
    assert (m, path) == ("POST", "/fapi/v1/algoOrder"), calls
    assert p["algoType"] == "CONDITIONAL" and p["type"] == "TAKE_PROFIT_MARKET" and p["side"] == "BUY"
    assert abs(float(p["triggerPrice"]) - 0.05364) < 1e-12 and "stopPrice" not in p
    assert p["clientAlgoId"] == "BSV32_SHORT_abc_TP" and "newClientOrderId" not in p
    assert p["positionSide"] == "SHORT" and "reduceOnly" not in p  # hedge mode: no reduceOnly
    rows = c.open_orders("SKYAIUSDT")
    assert rows[0]["type"] == "TAKE_PROFIT_MARKET" and rows[0]["side"] == "BUY" and rows[0]["orderId"] == 777
    assert rows[0]["stopPrice"] == "0.05364" and rows[0]["algo"] is True
    calls.clear()
    c.cancel_all_orders("SKYAIUSDT")
    assert [x[1] for x in calls] == ["/fapi/v1/allOpenOrders", "/fapi/v1/algoOpenOrders"], calls


def test_calendar_cached_until_a_close() -> None:
    import time as _t

    c = BinanceConnector(BinanceConfig())
    c.cfg.api_key = "k"
    from calendar_pnl import calendar_tz_name

    c._last_good_calendar = {"ok": True, "tz": calendar_tz_name(), "total_pnl": -1.0,
                             "days": [{"date": "2026-12-14", "pnl": -1.0, "trades": 1}]}
    c._last_good_calendar_ts = _t.time()
    c._fetch_realized_income_rows = lambda *a, **k: (_ for _ in ()).throw(AssertionError("income fetched"))
    out = c.trade_pnl_calendar(30)
    assert out["total_pnl"] == -1.0 and out["ok"]  # served from cache, no income call
    c.note_user_fill({"x": "TRADE", "X": "FILLED", "s": "SKYAIUSDT", "S": "BUY", "ps": "SHORT", "l": "1",
                      "L": "0.05", "rp": "-20.3", "n": "0.1", "N": "USDT", "t": 9, "i": 9, "T": 9, "c": "c", "z": "1"})
    assert c._calendar_dirty is True  # a close forces the next read to rebuild


def test_wallet_follows_account_update_stream() -> None:
    c = BinanceConnector(BinanceConfig())
    c.cfg.api_key = "k"
    c._last_good_account = {"balance": 4941.97, "equity": 4941.97, "profit": 0.0, "margin_free": 4941.97}
    c._user_stream_live = True
    c.note_account_update({"m": "ORDER", "B": [{"a": "USDT", "wb": "4952.75322160", "cw": "4952.75", "bc": "0"}]})
    a = c._sticky_account(warning="weight")
    assert a["balance"] == 4952.7532216 and abs(a["margin_free"] - 4952.7532216) < 1e-9
    assert "stale" not in a and "warning" not in a  # stream live: pushed balance is current
    c._user_stream_live = False
    assert c._sticky_account(warning="weight")["stale"] is True
    c.note_account_update({"m": "FUNDING_FEE", "B": [{"a": "BNB", "wb": "1"}]})  # other asset ignored
    assert c._last_good_account["balance"] == 4952.7532216


def test_testnet_header_weight_does_not_pause() -> None:
    import os
    from binance_connector import BinanceConnector, BinanceConfig

    os.environ.pop("TESTNET_TRUST_WEIGHT_HEADER", None)
    c = BinanceConnector(BinanceConfig(paper=False, testnet=True, api_key="k", api_secret="s"))
    c._note_rest_success("1900", signed=True, path="/fapi/v1/time")
    c._raise_if_weight_cooling(True, method="GET", path="/fapi/v1/openAlgoOrders", params={"symbol": "XUSDT"})
    assert c._weight_pause_left() == 0.0, "testnet soft header must not pause"
    for w in ("2100", "2473", "5800"):
        c._note_rest_success(w, signed=True, path="/fapi/v2/balance")
    assert c._weight_pause_left() == 0.0, "no testnet header may pause, however high"
    assert c.used_weight_1m() < 800.0, "nor hold the 24h refresh gate"
    c._engage_rest_cool("429", 10.0)
    assert c.rest_cooling_left() > 5.0, "a real 429 still stops requests"
    m = BinanceConnector(BinanceConfig(paper=False, testnet=False, api_key="k", api_secret="s"))
    m._note_rest_success("1900", signed=True)
    assert m._weight_pause_left() > 0.0, "mainnet soft header still pauses"
    print("OK testnet header never pauses; real 429 and mainnet header still do")


def test_exchange_stop_goes_to_algo_service() -> None:
    c = BinanceConnector(BinanceConfig())
    calls = []

    def fake(method, path, params=None, signed=False, timeout=10.0, *a, **kw):
        calls.append((method, path, dict(params or {})))
        return {"algoId": 778} if path == "/fapi/v1/algoOrder" else {}

    c._request = fake
    c._request_keepalive = fake
    c.get_symbol_spec = lambda sym: {"tickSize": 0.00001, "stepSize": 1.0}
    c.is_hedge_mode = lambda: True
    r = c.place_sl_market("MIRAUSDT", "SELL", 0.03564, 7575.4, client_id="BSV32_SHORT_abc_SL")
    assert r == {"ok": True, "order_id": 778}, r
    m, path, p = calls[-1]
    assert (m, path) == ("POST", "/fapi/v1/algoOrder")
    assert p["type"] == "STOP_MARKET" and p["side"] == "BUY" and p["positionSide"] == "SHORT"
    assert p["workingType"] == "CONTRACT_PRICE" and abs(float(p["triggerPrice"]) - 0.03564) < 1e-12
    assert float(p["quantity"]) == 7575.0 and "reduceOnly" not in p
    print("OK exchange stop: STOP_MARKET via Algo API, last-price trigger, hedge SHORT side")


def test_tick_stream_mark_price():
    """App PnL must use Binance's mark (markPrice@1s), not a frozen cached book."""
    import time as _t
    import tick_stream as ts

    assert ts._parse_mark_price({"e": "markPriceUpdate", "s": "aiausdt", "p": "0.04216627"}) == ("AIAUSDT", 0.04216627)
    assert ts._parse_mark_price({"e": "bookTicker", "s": "AIAUSDT", "b": "1", "a": "2"}) is None
    assert ts._parse_mark_price({"e": "markPriceUpdate", "s": "AIAUSDT", "p": "0"}) is None
    s = ts.BinanceTickStream(get_testnet=lambda: True)
    assert s.get_mark("AIAUSDT") is None
    s._marks["AIAUSDT"] = (_t.time(), 0.0421)
    assert s.get_mark("aiausdt") == 0.0421
    s._marks["AIAUSDT"] = (_t.time() - 30, 0.0421)
    assert s.get_mark("AIAUSDT") is None, "stale mark must not be served"
    print("OK tick stream: markPrice parsed, fresh-only")


if __name__ == "__main__":
    test_tick_stream_mark_price()
    test_exchange_stop_goes_to_algo_service()
    test_testnet_header_weight_does_not_pause()
    test_wallet_follows_account_update_stream()
    test_calendar_cached_until_a_close()
    test_tp_goes_to_algo_service()
    test_multi_fill_close_keeps_every_fill()
    test_hydrate_and_remember_keep_fills()
    test_stream_entry_appears_in_history()
    test_stream_close_is_close()
    test_sticky_respects_symbol()
    test_floating_from_account_field_name()
    print("test_history_stream: ALL OK")
