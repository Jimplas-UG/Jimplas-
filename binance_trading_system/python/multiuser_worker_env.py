"""Env for a per-trader bridge worker. Pins frozen live knobs; does not edit strategy code."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping

from multiuser_store import MultiUserStore, safe_user_id

# Live frozen contract. Workers must not inherit a test variant or SCANNER_EXEC=1
# from the parent shell.
FROZEN_WORKER_ENV = {
    "HOST": "127.0.0.1",
    "SCANNER_EXEC": "0",
    "SCANNER_VARIANT": "band_20_40",
    "SCANNER_RECOVERY_HEDGES": "0",
}


def worker_env(
    store: MultiUserStore,
    user_id: str,
    port: int,
    *,
    testnet: bool,
    parent: Mapping[str, str] | None = None,
) -> dict[str, str]:
    uid = safe_user_id(user_id)
    env = dict(parent if parent is not None else os.environ)
    env.update(FROZEN_WORKER_ENV)
    env["PORT"] = str(int(port))
    env["WORKER_ACCOUNT_ID"] = uid
    env["BINANCE_SESSION_FILE"] = str(store.session_path(user_id))
    env["BRIDGE_LOCK_FILE"] = str(store.lock_path(user_id))
    env["SCANNER_RISK_CONFIG_PATH"] = str(store.risk_path(user_id))
    env["LOG_DIR"] = str(store.log_dir(user_id))
    env["BINANCE_TESTNET"] = "1" if testnet else "0"
    env["BINANCE_PAPER"] = "0"
    # Keys live in the session file, not the process table.
    env.pop("BINANCE_API_KEY", None)
    env.pop("BINANCE_API_SECRET", None)
    return env


def worker_script_path() -> Path:
    override = (os.environ.get("MULTIUSER_WORKER_SCRIPT") or "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parent / "main.py"
