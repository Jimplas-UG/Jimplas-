"""v1 multi-trader connect: two isolated workers, no key overwrite, no dual-exec.

Uses the dummy HTTP worker (no Binance, no orders). Frozen strategy modules are
not imported.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

TMP = tempfile.mkdtemp(prefix="bsv3-mu-")
os.environ["SESSION_ENC_KEY"] = "k" * 40
os.environ["MULTIUSER_DATA_DIR"] = TMP
os.environ["SCANNER_EXEC"] = "0"

from execution_guard import InstanceLock  # noqa: E402
from multiuser_store import MultiUserStore, fingerprint_api_key  # noqa: E402
from multiuser_supervisor import ConnectError, Supervisor  # noqa: E402
from session_store import load_binance_session  # noqa: E402

DUMMY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "multiuser_dummy_worker.py")
TRADER_A = ("akAAAA1111aaaaaaaaaaaaaaaaaaaaaaaa", "asAAAA1111aaaaaaaaaaaaaaaaaaaaaaaa")
TRADER_B = ("akBBBB2222bbbbbbbbbbbbbbbbbbbbbbbb", "asBBBB2222bbbbbbbbbbbbbbbbbbbbbbbb")


def _sup() -> Supervisor:
    return Supervisor(TMP, worker_script=DUMMY, port_base=19701, max_workers=4, health_timeout_s=12.0)


def _get(port: int, path: str) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as r:
        return json.loads(r.read().decode("utf-8"))


def _post(port: int, path: str, body: dict) -> dict:
    raw = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=raw,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=3) as r:
        return json.loads(r.read().decode("utf-8"))


def test_two_session_files_do_not_overwrite() -> None:
    store = MultiUserStore(TMP)
    store.save_keys("user-a", *TRADER_A, True)
    store.save_keys("user-b", *TRADER_B, True)
    a = load_binance_session(path=store.session_path("user-a"))
    b = load_binance_session(path=store.session_path("user-b"))
    assert a and a["api_key"] == TRADER_A[0]
    assert b and b["api_key"] == TRADER_B[0]
    raw_a = store.session_path("user-a").read_text(encoding="utf-8")
    assert TRADER_A[1] not in raw_a
    print("OK store: two encrypted sessions, neither overwrites the other")


def test_two_lock_files_can_both_acquire() -> None:
    store = MultiUserStore(TMP)
    la = InstanceLock(str(store.lock_path("user-a")))
    lb = InstanceLock(str(store.lock_path("user-b")))
    assert la.acquire() is True
    assert lb.acquire() is True
    la.release()
    lb.release()
    print("OK InstanceLock: two traders, two lock files, both run")


def test_two_workers_stay_connected() -> None:
    sup = _sup()
    try:
        a = sup.connect("user-a", *TRADER_A, True)
        b = sup.connect("user-b", *TRADER_B, True)
        assert a["ok"] and b["ok"]
        assert a["port"] != b["port"]
        ha = _get(a["port"], "/health")
        hb = _get(b["port"], "/health")
        assert ha["worker"] == "user-a"
        assert hb["worker"] == "user-b"
        la = _post(a["port"], "/api/login", {"api_key": TRADER_A[0], "api_secret": TRADER_A[1], "testnet": True})
        lb = _post(b["port"], "/api/login", {"api_key": TRADER_B[0], "api_secret": TRADER_B[1], "testnet": True})
        assert la["worker"] == "user-a" and la["account"]["login"] == TRADER_A[0][-4:]
        assert lb["worker"] == "user-b" and lb["account"]["login"] == TRADER_B[0][-4:]
        sa = _get(a["port"], "/api/status")
        sb = _get(b["port"], "/api/status")
        assert sa["key_tail"] == TRADER_A[0][-4:]
        assert sb["key_tail"] == TRADER_B[0][-4:]
        assert sa["key_tail"] != sb["key_tail"]
        print(f"OK workers: A :{a['port']} and B :{b['port']} both connected, keys isolated")
    finally:
        sup.stop_all()


def test_duplicate_fingerprint_refused() -> None:
    sup = _sup()
    try:
        a = sup.connect("user-a", *TRADER_A, True)
        assert a["ok"]
        try:
            sup.connect("user-b", TRADER_A[0], TRADER_A[1], True)
            raise AssertionError("duplicate key must be refused")
        except ConnectError as e:
            assert e.reason == "api_key_in_use"
            assert e.http == 409
        # A is still the one holding the key
        rec = sup.get("user-a")
        assert rec and rec.get("fingerprint") == fingerprint_api_key(TRADER_A[0])
        live = _get(a["port"], "/health")
        assert live["worker"] == "user-a"
        print("OK fingerprint: second trader cannot attach the same API key")
    finally:
        sup.stop_all()


def test_reconnect_same_trader_reuses_worker() -> None:
    sup = _sup()
    try:
        first = sup.connect("user-a", *TRADER_A, True)
        second = sup.connect("user-a", *TRADER_A, True)
        assert second.get("reused") is True
        assert second["port"] == first["port"]
        print("OK reconnect: same trader + same key reuses the worker")
    finally:
        sup.stop_all()


def test_worker_env_never_enables_exec() -> None:
    from multiuser_worker_env import FROZEN_WORKER_ENV, worker_env

    store = MultiUserStore(TMP)
    env = worker_env(store, "user-a", 19777, testnet=True, parent={"SCANNER_EXEC": "1", "SCANNER_VARIANT": "sep_retrace07"})
    assert env["SCANNER_EXEC"] == "0"
    assert env["SCANNER_VARIANT"] == "band_20_40"
    assert env["SCANNER_RECOVERY_HEDGES"] == "0"
    assert env["HOST"] == "127.0.0.1"
    assert "BINANCE_API_KEY" not in env
    assert FROZEN_WORKER_ENV["SCANNER_EXEC"] == "0"
    print("OK worker env: SCANNER_EXEC forced off, live variant pinned, keys not in env")


if __name__ == "__main__":
    test_two_session_files_do_not_overwrite()
    test_two_lock_files_can_both_acquire()
    test_worker_env_never_enables_exec()
    test_two_workers_stay_connected()
    test_duplicate_fingerprint_refused()
    test_reconnect_same_trader_reuses_worker()
    print()
    print("VERDICT  multi-trader isolated Binance connect: SUPPORTED")
    print("         MULTIUSER_ENABLED workers, one process per JWT user,")
    print("         duplicate API key refused, SCANNER_EXEC stays 0")
    print("ALL MULTIUSER_WORKER TESTS PASSED")
