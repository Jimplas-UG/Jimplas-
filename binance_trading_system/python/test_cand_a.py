"""cand_a variant: band_20_40 plus 3% pullback, $30M volume, 24 h coin block after a stop.

Run as its own process so SCANNER_VARIANT is read at import.
"""
from __future__ import annotations

import os
import sys

os.environ["SCANNER_VARIANT"] = "cand_a"
for k in ("SCANNER_RECOVERY_HEDGES", "SCANNER_RETRACE_PCT", "SCANNER_MIN_QUOTE_VOL_24H",
          "SCANNER_INVALIDATION_COOLDOWN_MS", "SCANNER_MIN_24H_PCT"):
    os.environ.pop(k, None)
os.environ.setdefault("SCANNER_EXEC", "0")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import momentum_scanner as ms  # noqa: E402
from frozen_strategy import assert_frozen_contract  # noqa: E402


def test_knobs() -> None:
    assert ms.SCANNER_VARIANT == "cand_a"
    assert abs(ms.RETRACE_ENTRY_PCT - 3.0) < 1e-9
    assert ms.MIN_QUOTE_VOL_24H >= 30_000_000.0
    assert ms.INVALIDATION_COOLDOWN_MS == 86_400_000
    assert abs(ms.SHORT_TP_PCT - 10.0) < 1e-9
    assert abs(ms.PAIR_INVALIDATION_PCT - 8.0) < 1e-9
    assert abs(ms.MIN_PCT_24H - 22.0) < 1e-9 and abs(ms.MAX_PCT_24H - 40.0) < 1e-9
    assert abs(ms.GAIN_THRESHOLD_PCT - 5.0) < 1e-9
    assert ms.RECOVERY_HEDGES_ENABLED is False
    print("OK cand_a knobs: retrace 3%, vol>=30M, 24h block, TP10/SL8, band 22-40")


def test_stop_blocks_coin_24h() -> None:
    sc = ms.MomentumScanner.__new__(ms.MomentumScanner)
    assert sc._cooldown_ms_for_reason("INVALIDATION") == 86_400_000
    assert sc._cooldown_ms_for_reason("SHORT_TP") < 86_400_000
    print("OK stop blocks the coin 24 h; TP does not")


def test_frozen_accepts() -> None:
    assert assert_frozen_contract()["strategy_id"] == "short_first_v1"
    print("OK frozen contract accepts cand_a")


if __name__ == "__main__":
    test_knobs()
    test_stop_blocks_coin_24h()
    test_frozen_accepts()
    print("test_cand_a: ALL OK")
