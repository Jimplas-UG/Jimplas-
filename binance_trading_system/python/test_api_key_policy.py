"""Phase 0 / S4: mainnet keys with withdrawals enabled (or unverifiable) are refused before use."""
from __future__ import annotations

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from api_key_policy import check_api_key, evaluate_restrictions  # noqa: E402

SAFE = {"ipRestrict": True, "enableWithdrawals": False, "enableFutures": True, "enableReading": True}


def test_withdrawals_refused() -> None:
    r = evaluate_restrictions({**SAFE, "enableWithdrawals": True})
    assert not r.ok and "WITHDRAWALS" in r.reason
    print("OK withdrawal-enabled key refused")


def test_no_futures_refused() -> None:
    r = evaluate_restrictions({**SAFE, "enableFutures": False})
    assert not r.ok and "Futures" in r.reason
    print("OK key without Futures refused")


def test_ip_whitelist() -> None:
    r = evaluate_restrictions({**SAFE, "ipRestrict": False}, require_ip_restrict=False)
    assert r.ok and any("IP" in w for w in r.warnings)
    r = evaluate_restrictions({**SAFE, "ipRestrict": False}, require_ip_restrict=True)
    assert not r.ok and "IP" in r.reason
    print("OK missing IP whitelist warns, or refuses when BINANCE_REQUIRE_IP_RESTRICT=1")


def test_safe_key_ok() -> None:
    r = evaluate_restrictions(SAFE, require_ip_restrict=True)
    assert r.ok and not r.warnings and r.permissions["withdrawals"] is False
    print("OK futures + read + IP-restricted key accepted")


def test_fetch_failure_fails_closed_on_mainnet() -> None:
    def boom():
        raise TimeoutError("api.binance.com timeout")

    r = check_api_key(boom, testnet=False)
    assert not r.ok and "could not verify" in r.reason
    assert not check_api_key(lambda: ["not", "a", "dict"], testnet=False).ok
    print("OK unverifiable mainnet key refused (fail closed)")


def test_testnet_and_paper_skipped() -> None:
    called = []
    r = check_api_key(lambda: called.append(1) or {}, testnet=True)
    assert r.ok and not r.checked and not called
    assert check_api_key(lambda: {}, testnet=False, paper=True).ok
    print("OK testnet / paper skip the mainnet-only restrictions endpoint")


def test_refusal_is_not_treated_as_env_mismatch() -> None:
    """main._is_key_env_mismatch must not retry a policy refusal on the other network."""
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py"), encoding="utf-8").read()
    assert '_KEY_REFUSED = "API key refused:"' in src
    assert re.search(r"def _is_key_env_mismatch\(err: str\) -> bool:\n\s+if \(err or \"\"\)\.startswith\(_KEY_REFUSED\)", src)
    assert "refused = _refuse_unsafe_key(testnet)" in src
    assert "refused = _refuse_unsafe_key(bool(connector.cfg.testnet))" in src  # /api/attach
    print("OK login and attach both run the key policy; refusals are not retried as env mix-ups")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("ALL API KEY POLICY TESTS PASSED")
