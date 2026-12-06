"""Can more than one trader connect their own Binance API to this bot?

Live architecture is one bridge process, one connector, one session file, one
scanner slot (docs/multi-user/01-AUDIT-AND-PLAN.md). This test proves that
contract: trader B's login replaces trader A. Isolated multi-account trading
is not implemented.

No live orders. Network is not required (time-sync is stubbed).
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

TMP = tempfile.mkdtemp(prefix="bsv3-multi-")
os.environ["BINANCE_SESSION_FILE"] = os.path.join(TMP, "session.json")
os.environ["SESSION_ENC_KEY"] = "k" * 40
os.environ["BRIDGE_LOCK_FILE"] = os.path.join(TMP, "bridge.lock")
os.environ.setdefault("SCANNER_EXEC", "0")
os.environ.setdefault("SCANNER_VARIANT", "band_20_40")

from binance_connector import BinanceConfig, BinanceConnector  # noqa: E402
from execution_guard import InstanceLock  # noqa: E402
from pair_isolation import PairIsolationGate  # noqa: E402
from session_store import load_binance_session, save_binance_session  # noqa: E402

TRADER_A = ("akAAAA1111aaaaaaaaaaaaaaaaaaaaaaaa", "asAAAA1111aaaaaaaaaaaaaaaaaaaaaaaa")
TRADER_B = ("akBBBB2222bbbbbbbbbbbbbbbbbbbbbbbb", "asBBBB2222bbbbbbbbbbbbbbbbbbbbbbbb")


def _connector() -> BinanceConnector:
    c = BinanceConnector(BinanceConfig(paper=True, testnet=True))
    c.sync_server_time = lambda force=False: None  # type: ignore[method-assign]
    return c


def test_session_file_holds_only_the_last_trader() -> None:
    save_binance_session(*TRADER_A, True)
    save_binance_session(*TRADER_B, True)
    got = load_binance_session()
    assert got is not None
    assert got["api_key"] == TRADER_B[0]
    assert got["api_secret"] == TRADER_B[1]
    assert got["api_key"] != TRADER_A[0]
    print("OK session file: trader B overwrites trader A (one slot)")


def test_connector_holds_only_the_last_keys() -> None:
    c = _connector()
    c.configure(*TRADER_A, True)
    assert c.cfg.api_key == TRADER_A[0]
    assert c._connected is True
    c.configure(*TRADER_B, True)
    assert c.cfg.api_key == TRADER_B[0]
    assert c.cfg.api_secret == TRADER_B[1]
    assert c.cfg.api_key != TRADER_A[0]
    print("OK connector: second login replaces the first key in memory")


def test_two_traders_cannot_both_stay_connected() -> None:
    c = _connector()
    c.configure(*TRADER_A, True)
    live_a = c.cfg.api_key
    c.configure(*TRADER_B, True)
    live_b = c.cfg.api_key
    both = {live_a, live_b}
    assert live_b == TRADER_B[0]
    assert TRADER_A[0] not in {c.cfg.api_key}
    assert len(both) == 2  # they were different, but only B remains
    print("OK isolation: both keys cannot stay live on one bridge")


def test_one_bridge_lock_per_host() -> None:
    a = InstanceLock(os.environ["BRIDGE_LOCK_FILE"])
    b = InstanceLock(os.environ["BRIDGE_LOCK_FILE"])
    assert a.acquire() is True
    assert b.acquire() is False, "second bridge on the same lock must be refused"
    a.release()
    assert b.acquire() is True
    b.release()
    print("OK InstanceLock: a second bridge process on this host is refused")


def test_one_pair_slot_is_process_global() -> None:
    gate = PairIsolationGate()
    ok_a, _ = gate.can_open("AAAUSDT", lambda: None, lambda: [])
    assert ok_a
    ok_b, err = gate.can_open("BBBUSDT", lambda: "AAAUSDT", lambda: [])
    assert not ok_b, err
    assert "one_pair" in err or "active" in err
    print("OK pair_gate: trader B cannot open a second symbol while A holds the slot")


def test_login_helper_same_as_bridge() -> None:
    """Mirrors main._attempt_binance_login's configure-then-replace, without HTTP."""
    c = _connector()
    c.cfg.paper = True

    def login(key: str, secret: str) -> str:
        c.configure(key, secret, True)
        c._connected = True
        return c.cfg.api_key

    assert login(*TRADER_A) == TRADER_A[0]
    assert login(*TRADER_B) == TRADER_B[0]
    assert c.cfg.api_key == TRADER_B[0]
    print("OK login path: last POST /api/login wins the single session")


if __name__ == "__main__":
    test_session_file_holds_only_the_last_trader()
    test_connector_holds_only_the_last_keys()
    test_two_traders_cannot_both_stay_connected()
    test_one_bridge_lock_per_host()
    test_one_pair_slot_is_process_global()
    test_login_helper_same_as_bridge()
    print()
    print("VERDICT  singleton bridge: last login overwrites (MULTIUSER_ENABLED=0)")
    print("         isolated connect is test_multiuser_workers.py (flag on)")
    print("ALL MULTI_TRADER_CONNECT TESTS PASSED")
