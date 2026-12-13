#!/usr/bin/env python3
"""Build the Contabo bundle from the working tree, including uncommitted fixes.

Allow-list only: the repo root also holds credentials and audit output, so a file ships only
if git tracks it under an allowed path or it is named in EXTRA.

  python deploy/contabo/make_bundle.py
"""
from __future__ import annotations

import io
import re
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "deploy" / "contabo" / "dist"
ALLOWED = (
    "backend/",
    "binance_trading_system/python/",
    "deploy/systemd/bilshenz-binance-api.service",
    "deploy/systemd/bilshenz-desk-api.service",
    "deploy/systemd/bilshenz-multiuser-supervisor.service",
    "deploy/ubuntu/healthcheck.sh",
    "deploy/contabo/",
    "frontend/",  # the APK is built on the server (deploy/contabo/build-apk.sh)
)
EXTRA = (
    "binance_trading_system/python/test_audit_nov_fixes.py",
    "binance_trading_system/python/test_band_20_40.py",
    "binance_trading_system/python/test_hedges_off.py",
    "binance_trading_system/python/execution_guard.py",
    "binance_trading_system/python/test_protective_layer.py",
    "binance_trading_system/python/sim/fake_exchange.py",
    "binance_trading_system/python/sim/harness.py",
    "binance_trading_system/python/sim/scenarios.py",
    "binance_trading_system/python/sim/run_matrix.py",
)
BLOCKED_NAME = re.compile(r"(^|/)(\.env[^/]*|_auth[^/]*|.*\.pem|.*\.key|id_(rsa|ed25519)[^/]*)$", re.I)
SECRET_VALUE = re.compile(
    rb"(?m)^\s*(BINANCE_API_KEY|BINANCE_API_SECRET|BRIDGE_TOKEN|DESK_API_KEY|AUTH_JWT_SECRET|SESSION_ENC_KEY)=\S+"
)
TEXT_LF = (".sh", ".service", ".timer", ".template")
SKIP_PARTS = {".venv", "node_modules", "__pycache__", "dist", ".pytest_cache", "android", ".expo",
              ".expo-web-test", ".expo-web-check", ".tools"}


def _posix(rel: str) -> str:
    return rel.replace("\\", "/")


def _skip(rel: str) -> bool:
    posix = _posix(rel)
    parts = posix.split("/")
    if any(p in SKIP_PARTS for p in parts):
        return True
    return posix.endswith((".tar.gz", ".pyc", ".pyo"))


def collect_files() -> list[str]:
    tracked = subprocess.check_output(["git", "ls-files", "-c"], cwd=ROOT, text=True).splitlines()
    files = [_posix(f) for f in tracked if f.startswith(ALLOWED)]
    files.extend(EXTRA)
    # New untracked Contabo scripts (e.g. start-services.sh) must ship even before git add.
    for child in (ROOT / "deploy" / "contabo").rglob("*"):
        if child.is_file():
            files.append(child.relative_to(ROOT).as_posix())
    return files


def main() -> int:
    files = collect_files()
    sha = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True).strip()
    OUT.mkdir(exist_ok=True)
    target = OUT / f"bilshenz-contabo-{sha}-dirty.tar.gz"
    count = 0
    refused = ""
    with tarfile.open(target, "w:gz") as tar:
        for rel in sorted(set(files)):
            path = ROOT / rel
            if not path.is_file():
                continue
            if _skip(rel):
                continue
            if BLOCKED_NAME.search(rel):
                print("skipped", rel)
                continue
            data = path.read_bytes()
            if SECRET_VALUE.search(data):
                refused = rel
                break
            if rel.endswith(TEXT_LF):
                data = data.replace(b"\r\n", b"\n")
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            info.mode = 0o755 if rel.endswith(".sh") else 0o644
            tar.addfile(info, io.BytesIO(data))
            count += 1
        stamp = f"{sha}-dirty\n".encode()
        info = tarfile.TarInfo("BUNDLE_SHA")
        info.size = len(stamp)
        tar.addfile(info, io.BytesIO(stamp))
    if refused:
        target.unlink()
        print("REFUSED secret value in", refused, "- no bundle written")
        return 1
    for old in OUT.glob("bilshenz-contabo-*.tar.gz"):
        if old != target:
            old.unlink()
            print("removed older bundle", old.name)
    print(f"{target}  files={count}  bytes={target.stat().st_size}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
