"""
Persist Binance API credentials across bridge restarts, encrypted at rest.
Cleared only on explicit POST /api/logout — desk app login does not disconnect.

Format v2 (Phase 0, finding S3 in docs/multi-user/01-AUDIT-AND-PLAN.md): AES-256-GCM.
  key   = HKDF-SHA256(SESSION_ENC_KEY, info="bilshenz-binance-session-v2"); SESSION_ENC_KEY >= 32 chars
  file  = {"v": 2, "alg": "AES-256-GCM", "kid": <key id>, "n": <nonce b64>, "c": <ciphertext+tag b64>}
  aad   = "bilshenz-binance-session-v2"
There is no fallback key. Without SESSION_ENC_KEY the session is not written to disk (the bridge
then reconnects from BINANCE_API_KEY/SECRET env or a fresh login after a restart).

Format v1 (before Dec 2026) was base64 + HMAC: the secret was readable by anyone who could read the
file. A v1 file is still read once so a running desk keeps its login; when SESSION_ENC_KEY is set it
is rewritten as v2 immediately.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

log = logging.getLogger("session_store")

_DEFAULT_PATH = Path(os.environ.get("BINANCE_SESSION_FILE", "/var/lib/bilshenz/binance-session.json"))
_AAD = b"bilshenz-binance-session-v2"
MIN_KEY_CHARS = 32


def _session_path() -> Path:
    return Path(os.environ.get("BINANCE_SESSION_FILE", str(_DEFAULT_PATH)))


def _aead_key() -> bytes | None:
    raw = os.environ.get("SESSION_ENC_KEY", "").strip()
    if len(raw) < MIN_KEY_CHARS:
        return None
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_AAD).derive(raw.encode("utf-8"))


def _key_id(key: bytes) -> str:
    return hashlib.sha256(b"kid|" + key).hexdigest()[:12]


def encryption_status() -> dict[str, Any]:
    """For /health and diagnostics. Never includes key material."""
    key = _aead_key()
    return {"session_encryption": "aes-256-gcm" if key else "disabled", "key_id": _key_id(key) if key else None}


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def save_binance_session(
    api_key: str, api_secret: str, testnet: bool, path: str | Path | None = None
) -> None:
    key = (api_key or "").strip()
    secret = (api_secret or "").strip()
    if not key or not secret:
        return
    aead = _aead_key()
    if aead is None:
        log.error(
            "SESSION_ENC_KEY missing or shorter than %s chars — Binance session NOT persisted "
            "(refusing to write the API secret unencrypted)",
            MIN_KEY_CHARS,
        )
        return
    payload = json.dumps(
        {"api_key": key, "api_secret": secret, "testnet": bool(testnet)},
        separators=(",", ":"),
    ).encode("utf-8")
    nonce = os.urandom(12)
    ct = AESGCM(aead).encrypt(nonce, payload, _AAD)
    envelope = json.dumps(
        {
            "v": 2,
            "alg": "AES-256-GCM",
            "kid": _key_id(aead),
            "n": base64.b64encode(nonce).decode("ascii"),
            "c": base64.b64encode(ct).decode("ascii"),
        },
        separators=(",", ":"),
    ).encode("utf-8")
    path = Path(path) if path is not None else _session_path()
    try:
        _write_atomic(path, envelope)
        log.info("Binance session persisted encrypted (%s, kid=%s)", path, _key_id(aead))
    except OSError as e:
        log.warning("could not persist Binance session: %s", e)


def _legacy_v1_sign_keys() -> list[bytes]:
    # Read-only compatibility with the old format; never used for writing. v1 picked the first of
    # these that was set when the file was written, and SESSION_ENC_KEY may be new since then.
    raws = [
        os.environ.get("SESSION_ENC_KEY", "").strip(),
        os.environ.get("BRIDGE_TOKEN", "").strip(),
        "bilshenz-session-v1",
    ]
    return [hashlib.sha256(r.encode("utf-8")).digest() for r in raws if r]


def _load_v1(envelope: dict[str, Any]) -> dict[str, Any] | None:
    payload = base64.b64decode(envelope.get("p", ""))
    sig = str(envelope.get("s", ""))
    for key in _legacy_v1_sign_keys():
        if hmac.compare_digest(hmac.new(key, payload, hashlib.sha256).hexdigest(), sig):
            return json.loads(payload.decode("utf-8"))
    log.warning("legacy Binance session signature mismatch — ignoring")
    return None


def _load_v2(envelope: dict[str, Any]) -> dict[str, Any] | None:
    aead = _aead_key()
    if aead is None:
        log.warning("encrypted Binance session found but SESSION_ENC_KEY is not set — ignoring")
        return None
    if envelope.get("kid") and envelope.get("kid") != _key_id(aead):
        log.warning("Binance session was encrypted with another SESSION_ENC_KEY (kid mismatch) — ignoring")
        return None
    try:
        nonce = base64.b64decode(envelope.get("n", ""))
        ct = base64.b64decode(envelope.get("c", ""))
        return json.loads(AESGCM(aead).decrypt(nonce, ct, _AAD).decode("utf-8"))
    except InvalidTag:
        log.warning("Binance session failed authentication (tampered or wrong key) — ignoring")
        return None


def load_binance_session(path: str | Path | None = None) -> dict[str, Any] | None:
    path = Path(path) if path is not None else _session_path()
    if not path.is_file():
        return None
    try:
        envelope = json.loads(path.read_text(encoding="utf-8"))
        version = envelope.get("v")
        if version == 2:
            data = _load_v2(envelope)
        elif version == 1:
            data = _load_v1(envelope)
            if data and data.get("api_key") and data.get("api_secret"):
                if _aead_key() is not None:
                    save_binance_session(
                        data["api_key"], data["api_secret"], bool(data.get("testnet")), path=path
                    )
                    log.info("legacy Binance session migrated to AES-256-GCM")
                else:
                    log.error(
                        "legacy UNENCRYPTED Binance session in use — set SESSION_ENC_KEY (>= %s chars) "
                        "to encrypt it on the next start",
                        MIN_KEY_CHARS,
                    )
        else:
            return None
        if not data or not data.get("api_key") or not data.get("api_secret"):
            return None
        return data
    except Exception as e:
        log.warning("could not load Binance session: %s", type(e).__name__)
        return None


def clear_binance_session(path: str | Path | None = None) -> None:
    path = Path(path) if path is not None else _session_path()
    try:
        if path.is_file():
            # Overwrite before unlinking so the ciphertext does not linger in the same blocks.
            size = path.stat().st_size
            with open(path, "r+b") as fh:
                fh.write(os.urandom(max(size, 1)))
                fh.flush()
                os.fsync(fh.fileno())
            path.unlink()
            log.info("Binance session cleared")
    except OSError as e:
        log.warning("could not clear Binance session: %s", e)
