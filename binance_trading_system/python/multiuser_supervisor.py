"""Spawn one isolated main.py (or dummy) worker per trader.

Binds workers to 127.0.0.1. Never sets SCANNER_EXEC=1. Duplicate API-key
fingerprints are refused so two processes cannot trade one account.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from multiuser_store import MultiUserStore, fingerprint_api_key, last4
from multiuser_worker_env import worker_env, worker_script_path

CREATE_NEW_PROCESS_GROUP = 0x00000200


class ConnectError(Exception):
    def __init__(self, reason: str, http: int = 400, extra: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.http = http
        self.extra = extra or {}


def _port_free(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def _pid_alive(pid: int | None) -> bool:
    if not pid or int(pid) <= 0:
        return False
    pid = int(pid)
    if sys.platform == "win32":
        try:
            import ctypes

            SYNCHRONIZE = 0x00100000
            handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, pid)
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            return False
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _get_json(url: str, timeout: float = 1.5) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError):
        return None


class Supervisor:
    def __init__(
        self,
        data_dir: str | Path,
        *,
        worker_script: str | Path | None = None,
        port_base: int | None = None,
        max_workers: int | None = None,
        health_timeout_s: float = 25.0,
    ) -> None:
        self.store = MultiUserStore(data_dir)
        self.worker_script = Path(worker_script) if worker_script else worker_script_path()
        self.port_base = int(port_base or os.environ.get("MULTIUSER_PORT_BASE", "18701"))
        self.max_workers = int(max_workers or os.environ.get("MULTIUSER_MAX_WORKERS", "8"))
        self.health_timeout_s = float(health_timeout_s)
        self._procs: dict[str, subprocess.Popen] = {}

    def _allocate_port(self) -> int:
        taken = {int(r.get("port") or 0) for r in self.store.list_records().values()}
        for port in range(self.port_base, self.port_base + 200):
            if port in taken:
                continue
            if _port_free(port):
                return port
        raise ConnectError("no_free_worker_port", 503)

    def _wait_health(self, port: int) -> dict[str, Any]:
        url = f"http://127.0.0.1:{port}/health"
        deadline = time.time() + self.health_timeout_s
        last: dict[str, Any] | None = None
        while time.time() < deadline:
            last = _get_json(url)
            if last and last.get("ok") is not False:
                return last
            time.sleep(0.15)
        raise ConnectError("worker_health_timeout", 504, {"port": port, "last": last})

    def _spawn(self, user_id: str, port: int, testnet: bool) -> subprocess.Popen:
        env = worker_env(self.store, user_id, port, testnet=testnet)
        log_path = self.store.log_dir(user_id) / "worker.stdout.log"
        log_fh = open(log_path, "ab", buffering=0)  # noqa: SIM115
        kwargs: dict[str, Any] = {
            "args": [sys.executable, "-u", str(self.worker_script)],
            "cwd": str(Path(self.worker_script).resolve().parent),
            "env": env,
            "stdout": log_fh,
            "stderr": subprocess.STDOUT,
            "stdin": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(**kwargs)
        proc._log_fh = log_fh  # type: ignore[attr-defined]
        return proc

    def _kill(self, user_id: str) -> None:
        proc = self._procs.pop(user_id, None)
        rec = self.store.get(user_id) or {}
        pid = int(rec.get("pid") or 0)
        if proc is None and pid and _pid_alive(pid):
            try:
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        capture_output=True,
                        check=False,
                    )
                else:
                    os.kill(pid, 15)
            except OSError:
                pass
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=4)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            fh = getattr(proc, "_log_fh", None)
            if fh:
                try:
                    fh.close()
                except Exception:
                    pass
        self.store.upsert(user_id, pid=None, port=None, status="stopped")

    def prune_dead(self) -> None:
        for uid, rec in list(self.store.list_records().items()):
            pid = rec.get("pid")
            if rec.get("status") == "running" and not _pid_alive(pid):
                self._procs.pop(uid, None)
                self.store.upsert(uid, pid=None, port=None, status="dead")

    def get(self, user_id: str) -> dict[str, Any] | None:
        rec = self.store.get(user_id)
        if not rec:
            return None
        if rec.get("status") == "running" and not _pid_alive(rec.get("pid")):
            self.store.upsert(user_id, pid=None, port=None, status="dead")
            rec = self.store.get(user_id)
        return rec

    def public_record(self, rec: dict[str, Any] | None) -> dict[str, Any] | None:
        if not rec:
            return None
        return {
            "ok": rec.get("status") == "running" and bool(rec.get("port")),
            "user_id": rec.get("user_id"),
            "port": rec.get("port"),
            "status": rec.get("status"),
            "last4": rec.get("last4"),
            "testnet": rec.get("testnet"),
            "pid": rec.get("pid"),
        }

    def connect(self, user_id: str, api_key: str, api_secret: str, testnet: bool = True) -> dict[str, Any]:
        user_id = (user_id or "").strip()
        api_key = (api_key or "").strip()
        api_secret = (api_secret or "").strip()
        if not user_id:
            raise ConnectError("user_id_required")
        if not api_key or not api_secret:
            raise ConnectError("api_credentials_required")

        self.prune_dead()
        fp = fingerprint_api_key(api_key)
        held = self.store.find_by_fingerprint(fp)
        if held and held[0] != user_id:
            other_id, other = held
            live = other.get("status") == "running" and _pid_alive(other.get("pid"))
            if live:
                raise ConnectError("api_key_in_use", 409)
            self.store.upsert(other_id, fingerprint=None)

        existing = self.store.get(user_id)
        if (
            existing
            and existing.get("status") == "running"
            and existing.get("fingerprint") == fp
            and _pid_alive(existing.get("pid"))
            and existing.get("port")
        ):
            # Same trader, same key: keep the worker, refresh encrypted session.
            self.store.save_keys(user_id, api_key, api_secret, testnet)
            rec = self.store.upsert(user_id, testnet=bool(testnet), last4=last4(api_key))
            out = self.public_record(rec) or {}
            out["ok"] = True
            out["reused"] = True
            return out

        running = [
            r
            for r in self.store.list_records().values()
            if r.get("status") == "running" and r.get("user_id") != user_id
        ]
        if len(running) >= self.max_workers:
            raise ConnectError("worker_limit", 429)

        if existing and existing.get("status") == "running":
            self._kill(user_id)

        self.store.save_keys(user_id, api_key, api_secret, testnet)
        port = self._allocate_port()
        proc = self._spawn(user_id, port, testnet)
        self._procs[user_id] = proc
        self.store.upsert(
            user_id,
            port=port,
            pid=proc.pid,
            status="starting",
            fingerprint=fp,
            last4=last4(api_key),
            testnet=bool(testnet),
        )
        try:
            self._wait_health(port)
        except ConnectError:
            self._kill(user_id)
            raise
        rec = self.store.upsert(user_id, status="running", port=port, pid=proc.pid)
        out = self.public_record(rec) or {}
        out["ok"] = True
        out["reused"] = False
        return out

    def stop(self, user_id: str, *, clear_keys: bool = False) -> dict[str, Any]:
        self._kill(user_id)
        if clear_keys:
            self.store.clear_keys(user_id)
            self.store.remove(user_id)
        rec = self.store.get(user_id)
        return {"ok": True, "stopped": True, "user_id": user_id, "record": self.public_record(rec)}

    def stop_all(self) -> None:
        for uid in list(self.store.list_records().keys()):
            try:
                self._kill(uid)
            except Exception:
                pass
        for uid in list(self._procs.keys()):
            try:
                self._kill(uid)
            except Exception:
                pass
