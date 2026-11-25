"""Recovery longs are off by default (operator-ordered Nov 23 2026).

Live default = a plain short (band_20_40: SHORT_TP -10% / INVALIDATION +8%). No Long 1 / Long 2, and no
SMART_EXIT or short trail on the naked short (those stay blocked while it is "still recovery eligible").
Run as its own process: the switch is read once at import.
"""
from __future__ import annotations

import os
import sys

os.environ.pop("SCANNER_RECOVERY_HEDGES", None)
os.environ.setdefault("SCANNER_EXEC", "0")
os.environ.setdefault("SCANNER_LONG_DELAY_MS", "0")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import momentum_scanner as ms  # noqa: E402
from momentum_scanner import CoinStrategy, LegPosition, MomentumScanner  # noqa: E402


class _Cfg:
    paper = False
    testnet = True


class _Conn:
    cfg = _Cfg()

    def exchange_long_qty(self, _s):
        return 0.0

    def __getattr__(self, _name):
        return lambda *a, **k: None


def _scanner() -> MomentumScanner:
    sc = MomentumScanner.__new__(MomentumScanner)
    sc._connector = _Conn()
    sc._exchange_has_short = lambda _s: True
    sc._exchange_has_long = lambda _s: True
    sc._short_settle_elapsed = lambda _c: True
    sc._long1_settle_elapsed = lambda _c: True
    sc._sync_short_entry_from_exchange = lambda c: float(c.short.entry)
    sc._partition_usd = 100.0
    return sc


def _coin(price: float) -> CoinStrategy:
    c = CoinStrategy(symbol="TESTUSDT", price=price)
    c.short = LegPosition(side="SELL", entry=1.0, qty=250.0, leverage=5, magic=ms.MAGIC_SHORT, tp_price=0.975)
    return c


def test_default_is_off() -> None:
    assert ms.RECOVERY_HEDGES_ENABLED is False
    print("OK recovery hedges off by default")


def test_no_long_at_plus_2_or_4() -> None:
    sc = _scanner()
    for px in (1.021, 1.041, 1.06):
        c = _coin(px)
        assert not sc._long1_entry_allowed(c), px
        c.long1_was_closed = True
        assert not sc._long2_entry_allowed(c), px
    print("OK no Long 1 at +2%, no Long 2 at +4%")


def test_naked_short_keeps_bracket() -> None:
    """Smart exit and the short trail stay blocked: the short exits at SHORT_TP or INVALIDATION only."""
    sc = _scanner()
    c = _coin(0.98)
    assert sc._recovery_still_eligible(c)
    c.short_trough_price = 0.977
    assert not sc._short_pullback_allowed(c, 0.992)
    print("OK naked short keeps the TP / invalidation bracket")


def test_status_reports_switch() -> None:
    src = open(ms.__file__, encoding="utf-8").read()
    assert '"recovery_hedges_enabled": RECOVERY_HEDGES_ENABLED' in src
    print("OK status reports recovery_hedges_enabled")


if __name__ == "__main__":
    for key, fn in list(globals().items()):
        if key.startswith("test_") and callable(fn):
            fn()
    print("ALL HEDGES-OFF TESTS PASSED")
