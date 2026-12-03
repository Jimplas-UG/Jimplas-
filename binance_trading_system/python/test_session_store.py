"""Phase 0 / S3: the stored Binance secret is AES-256-GCM encrypted, never readable from the file."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

TMP = tempfile.mkdtemp(prefix="bsv3-session-")
os.environ["BINANCE_SESSION_FILE"] = os.path.join(TMP, "session.json")
KEY_A = "k" * 40
KEY_B = "z" * 40
API_KEY = "AKtestKEY0123456789abcdef"
SECRET = "SECRETtest9876543210zyxwvutsrqponm"

import session_store as ss  # noqa: E402


def _path() -> str:
    return os.environ["BINANCE_SESSION_FILE"]


def _raw() -> str:
    with open(_path(), encoding="utf-8") as fh:
        return fh.read()


def _reset() -> None:
    if os.path.exists(_path()):
        os.remove(_path())


def test_roundtrip_and_no_plaintext() -> None:
    _reset()
    os.environ["SESSION_ENC_KEY"] = KEY_A
    ss.save_binance_session(API_KEY, SECRET, True)
    raw = _raw()
    env = json.loads(raw)
    assert env["v"] == 2 and env["alg"] == "AES-256-GCM", env
    for needle in (SECRET, API_KEY, base64.b64encode(SECRET.encode()).decode()[:20]):
        assert needle not in raw, "secret material visible in session file"
    got = ss.load_binance_session()
    assert got == {"api_key": API_KEY, "api_secret": SECRET, "testnet": True}, got
    print("OK v2 roundtrip, no plaintext or base64 secret in the file")


def test_wrong_key_and_tamper_rejected() -> None:
    _reset()
    os.environ["SESSION_ENC_KEY"] = KEY_A
    ss.save_binance_session(API_KEY, SECRET, False)
    os.environ["SESSION_ENC_KEY"] = KEY_B
    assert ss.load_binance_session() is None
    os.environ["SESSION_ENC_KEY"] = KEY_A
    env = json.loads(_raw())
    ct = bytearray(base64.b64decode(env["c"]))
    ct[0] ^= 1
    env["c"] = base64.b64encode(bytes(ct)).decode()
    env.pop("kid")
    with open(_path(), "w", encoding="utf-8") as fh:
        json.dump(env, fh)
    assert ss.load_binance_session() is None
    print("OK wrong key and tampered ciphertext are rejected")


def test_no_key_means_no_write() -> None:
    _reset()
    for value in ("", "short-key"):
        os.environ["SESSION_ENC_KEY"] = value
        ss.save_binance_session(API_KEY, SECRET, True)
        assert not os.path.exists(_path()), f"wrote session with key {value!r}"
    os.environ.pop("SESSION_ENC_KEY", None)
    assert ss.encryption_status()["session_encryption"] == "disabled"
    print("OK no (or short) SESSION_ENC_KEY: secret is never written")


def _write_v1(sign_secret: str) -> None:
    payload = json.dumps({"api_key": API_KEY, "api_secret": SECRET, "testnet": True}, separators=(",", ":")).encode()
    sig = hmac.new(hashlib.sha256(sign_secret.encode()).digest(), payload, hashlib.sha256).hexdigest()
    with open(_path(), "w", encoding="utf-8") as fh:
        json.dump({"v": 1, "p": base64.b64encode(payload).decode(), "s": sig}, fh)


def test_v1_migrates_to_v2() -> None:
    _reset()
    os.environ.pop("SESSION_ENC_KEY", None)
    os.environ.pop("BRIDGE_TOKEN", None)
    os.environ["SESSION_ENC_KEY"] = KEY_A
    # v1 was signed with whichever key was set back then: hard-coded default, BRIDGE_TOKEN or SESSION_ENC_KEY.
    os.environ["BRIDGE_TOKEN"] = "bridge-token-old"
    for signer in ("bilshenz-session-v1", "bridge-token-old", KEY_A):
        _reset()
        _write_v1(signer)
        got = ss.load_binance_session()
        assert got and got["api_secret"] == SECRET, signer
        env = json.loads(_raw())
        assert env["v"] == 2 and SECRET not in _raw(), signer
        assert ss.load_binance_session()["api_secret"] == SECRET
    _reset()
    _write_v1("some-other-key")
    assert ss.load_binance_session() is None
    os.environ.pop("BRIDGE_TOKEN", None)
    print("OK legacy v1 session (any old signing key) is rewritten as v2 on first load")


def test_clear_removes_file() -> None:
    os.environ["SESSION_ENC_KEY"] = KEY_A
    ss.save_binance_session(API_KEY, SECRET, True)
    ss.clear_binance_session()
    assert not os.path.exists(_path())
    print("OK clear removes the session file")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("ALL SESSION STORE TESTS PASSED")
