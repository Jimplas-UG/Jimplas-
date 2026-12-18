"""Paper books: same signals, band filter, TP/SL, stop block, never touch live trading."""
from __future__ import annotations

import os
import tempfile

import shadow_variant as SV


def test_books() -> None:
    path = os.path.join(tempfile.gettempdir(), f"shadow-test-{os.getpid()}.json")
    if os.path.exists(path):
        os.remove(path)
    b = SV.ShadowBooks(path)
    t = 1_000_000
    # 37.7% coin (like NOT): only the live band takes it.
    b.on_signal("NOTUSDT", 1.0, 37.7, t)
    s = b.summary()
    assert s["cap40"]["open"] == "NOTUSDT" and s["cap35"]["open"] is None, s
    # 30% coin while cap40 is busy: only cap35 takes it (the freed-slot effect).
    b.on_signal("AAAUSDT", 2.0, 30.0, t + 1)
    s = b.summary()
    assert s["cap35"]["open"] == "AAAUSDT" and s["cap40"]["open"] == "NOTUSDT", s
    b.on_price("NOTUSDT", 0.89, t + 2)  # TP for cap40
    b.on_price("AAAUSDT", 2.2, t + 3)  # +10% -> SL for cap35, fills at market
    s = b.summary()
    assert s["cap40"]["trades"] == 1 and s["cap40"]["net"] > 24, s
    assert s["cap35"]["trades"] == 1 and s["cap35"]["net"] < -25, s
    # 24h stop block: cap35 must not re-take AAAUSDT inside 24 h.
    b.on_signal("AAAUSDT", 2.0, 30.0, t + 10)
    assert b.summary()["cap35"]["open"] is None
    assert b.summary()["cap40"]["open"] == "AAAUSDT"  # cap40 never stopped on it
    b.on_signal("AAAUSDT", 2.0, 30.0, t + SV.STOP_BLOCK_MS + 10)
    assert b.summary()["cap35"]["open"] == "AAAUSDT"
    # Survives restart.
    b2 = SV.ShadowBooks(path)
    assert b2.summary()["cap35"]["trades"] == 1 and b2.summary()["cap40"]["open"] == "AAAUSDT"
    os.remove(path)
    print("OK shadow books: band, freed slot, TP/SL, stop block, restart")


def test_scanner_hook_is_harmless() -> None:
    src = open(os.path.join(os.path.dirname(__file__), "momentum_scanner.py"), encoding="utf-8").read()
    assert src.count("self._shadow.on_") == 2
    # Every hook is inside try/except and the module has no order path.
    mod = open(SV.__file__, encoding="utf-8").read()
    for word in ("place_order", "close_position", "_connector", "requests"):
        assert word not in mod, word
    print("OK shadow hook: paper only")


if __name__ == "__main__":
    test_books()
    test_scanner_hook_is_harmless()
    print("test_shadow_variant: ALL OK")
