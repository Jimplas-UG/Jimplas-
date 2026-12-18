#!/usr/bin/env python3
"""Run all Python trading tests before APK release."""
from __future__ import annotations

import os
import subprocess
import sys

ROOT = os.path.dirname(__file__)
TESTS = [
    "test_execution_engine.py",
    "test_exec_session.py",
    "test_scanner_15m.py",
    "test_strategy_guards.py",
    "test_frozen_strategy.py",
    "test_exec_integration.py",
    "test_one_pair_isolation.py",
    "test_close_orders.py",
    "test_adopt_exchange.py",
    "test_leverage_policy.py",
    "test_deal_pnl.py",
    "test_calendar_pnl.py",
    "test_history_stream.py",
    "test_desk_agents.py",
    "test_trade_history.py",
    "test_history_cache.py",
    "test_permanent_leak_locks.py",
    "test_sep23_capital_locks.py",
    "test_desk_quality.py",
    "test_post_fix_stress.py",
    "test_audit_nov_fixes.py",
    "test_protective_layer.py",
    "test_hedges_off.py",
    "test_band_20_40.py",
    "test_cand_a.py",
    "test_shadow_variant.py",
    "test_session_store.py",
    "test_api_key_policy.py",
    "test_multi_trader_connect.py",
    "test_multiuser_workers.py",
]


def main() -> int:
    failed = 0
    for name in TESTS:
        path = os.path.join(ROOT, name)
        if not os.path.isfile(path):
            print("SKIP missing", name)
            continue
        print("==>", name)
        r = subprocess.run([sys.executable, path], cwd=ROOT)
        if r.returncode != 0:
            failed += 1
            print("FAILED", name)
        else:
            print("PASSED", name)
    if failed:
        print(f"\n{failed} test suite(s) failed")
        return 1
    print("\nALL_TESTS_PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
