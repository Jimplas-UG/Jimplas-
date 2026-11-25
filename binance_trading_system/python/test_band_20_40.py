"""Opt-in band_20_40 variant: same 15m short, 24h 20–40% band, TP 10 / SL 8.

Run as its own process so SCANNER_VARIANT is read at import.
"""
from __future__ import annotations

import os
import sys

os.environ["SCANNER_VARIANT"] = "band_20_40"
os.environ.pop("SCANNER_RECOVERY_HEDGES", None)
os.environ.setdefault("SCANNER_EXEC", "0")
os.environ.setdefault("SCANNER_LONG_DELAY_MS", "0")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import momentum_scanner as ms  # noqa: E402
from frozen_strategy import assert_frozen_contract  # noqa: E402
from momentum_scanner import CoinStrategy, MomentumScanner  # noqa: E402


class _Cfg:
    paper = False
    testnet = True


class _Conn:
    cfg = _Cfg()

    def __getattr__(self, _name):
        return lambda *a, **k: None


def _scanner() -> MomentumScanner:
    sc = MomentumScanner.__new__(MomentumScanner)
    sc._connector = _Conn()
    sc._band_skip_log_ms = {}
    sc._liquidity_skip_log_ms = {}
    sc._volume_map_ready = True
    sc._partition_usd = 100.0
    return sc


def test_variant_knobs() -> None:
    assert ms.SCANNER_VARIANT == "band_20_40"
    assert abs(ms.SHORT_TP_PCT - 10.0) < 1e-9
    assert abs(ms.PAIR_INVALIDATION_PCT - 8.0) < 1e-9
    assert abs(ms.MIN_PCT_24H - 20.0) < 1e-9
    assert abs(ms.MAX_PCT_24H - 40.0) < 1e-9
    assert ms.MIN_QUOTE_VOL_24H >= 15_000_000.0
    assert ms.RECOVERY_HEDGES_ENABLED is False
    assert abs(ms.GAIN_THRESHOLD_PCT - 5.0) < 1e-9
    assert abs(ms.RETRACE_ENTRY_PCT - 0.7) < 1e-9
    print("OK band_20_40 knobs TP10/SL8 24h 20-40 vol>=15M hedges off")


def test_frozen_accepts_variant() -> None:
    snap = assert_frozen_contract()
    assert snap["strategy_id"] == "short_first_v1"
    print("OK frozen contract accepts band_20_40")


def test_band_rejects_outside() -> None:
    sc = _scanner()
    c = CoinStrategy(symbol="TESTUSDT", price=1.0, pct_24h=12.0)
    assert sc._24h_band_ok(c) is False
    c.pct_24h = 41.0
    assert sc._24h_band_ok(c) is False
    c.pct_24h = 25.0
    assert sc._24h_band_ok(c) is True
    c.pct_24h = 20.0
    assert sc._24h_band_ok(c) is True
    c.pct_24h = 40.0
    assert sc._24h_band_ok(c) is True
    print("OK 24h band allows 20-40 inclusive, rejects 12 and 41")


if __name__ == "__main__":
    for key, fn in list(globals().items()):
        if key.startswith("test_") and callable(fn):
            fn()
    print("ALL BAND_20_40 TESTS PASSED")
