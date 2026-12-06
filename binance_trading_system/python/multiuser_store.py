"""Per-trader registry and encrypted Binance sessions (multi-user v1).

No strategy logic. Secrets stay in per-user AES-256-GCM session files
(session_store.py). The registry JSON never holds api_secret.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from pathlib import Path
from typing import Any

from session_store import clear_binance_session, load_binance_session, save_binance_session

_SAFE_ID = re.compile(r"[^A-Za-z0-9._-]+")
_lock = threading.RLock()


def fingerprint_api_key(api_key: str) -> str:
    return hashlib.sha256((api_key or "").strip().encode("utf-8")).hexdigest()


def last4(api_key: str) -> str:
    k = (api_key or "").strip()
    return k[-4:] if len(k) >= 4 else ""


def safe_user_id(user_id: str) -> str:
    raw = (user_id or "").strip()
    if not raw:
        raise ValueError("user_id required")
    cleaned = _SAFE_ID.sub("_", raw)[:80]
    if not cleaned:
        raise ValueError("user_id empty after sanitise")
    return cleaned


class MultiUserStore:
    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.registry_path = self.data_dir / "registry.json"
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def account_dir(self, user_id: str) -> Path:
        d = self.data_dir / "accounts" / safe_user_id(user_id)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def session_path(self, user_id: str) -> Path:
        return self.account_dir(user_id) / "session.json"

    def lock_path(self, user_id: str) -> Path:
        return self.account_dir(user_id) / "bridge.lock"

    def risk_path(self, user_id: str) -> Path:
        return self.account_dir(user_id) / "scanner-risk.json"

    def log_dir(self, user_id: str) -> Path:
        d = self.account_dir(user_id) / "logs"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _read_registry(self) -> dict[str, Any]:
        if not self.registry_path.is_file():
            return {"users": {}}
        try:
            data = json.loads(self.registry_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"users": {}}
        users = data.get("users")
        if not isinstance(users, dict):
            users = {}
        return {"users": users}

    def _write_registry(self, data: dict[str, Any]) -> None:
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.registry_path.with_suffix(".json.tmp")
        payload = json.dumps(data, indent=2, sort_keys=True).encode("utf-8")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
        os.replace(tmp, self.registry_path)

    def list_records(self) -> dict[str, dict[str, Any]]:
        with _lock:
            return dict(self._read_registry()["users"])

    def get(self, user_id: str) -> dict[str, Any] | None:
        rec = self.list_records().get(user_id)
        return dict(rec) if isinstance(rec, dict) else None

    def upsert(self, user_id: str, **fields: Any) -> dict[str, Any]:
        with _lock:
            data = self._read_registry()
            cur = dict(data["users"].get(user_id) or {})
            cur.update(fields)
            cur["user_id"] = user_id
            data["users"][user_id] = cur
            self._write_registry(data)
            return dict(cur)

    def remove(self, user_id: str) -> None:
        with _lock:
            data = self._read_registry()
            data["users"].pop(user_id, None)
            self._write_registry(data)

    def find_by_fingerprint(self, fp: str) -> tuple[str, dict[str, Any]] | None:
        if not fp:
            return None
        for uid, rec in self.list_records().items():
            if rec.get("fingerprint") == fp:
                return uid, dict(rec)
        return None

    def save_keys(self, user_id: str, api_key: str, api_secret: str, testnet: bool) -> str:
        path = self.session_path(user_id)
        save_binance_session(api_key, api_secret, testnet, path=path)
        fp = fingerprint_api_key(api_key)
        self.upsert(
            user_id,
            fingerprint=fp,
            last4=last4(api_key),
            testnet=bool(testnet),
        )
        return fp

    def load_keys(self, user_id: str) -> dict[str, Any] | None:
        return load_binance_session(path=self.session_path(user_id))

    def clear_keys(self, user_id: str) -> None:
        clear_binance_session(path=self.session_path(user_id))
