#!/usr/bin/env python3
"""Reachability smoke for a Contabo (or any) VPS. Prints no secrets.

  set VPS_HOST=x.x.x.x
  python deploy/contabo/probe-host.py

Or: python deploy/contabo/probe-host.py x.x.x.x
"""
from __future__ import annotations

import json
import os
import socket
import sys
import urllib.error
import urllib.request

PUBLIC_PORTS = (22, 80, 443)
MUST_BE_CLOSED = (8766, 8791, 8770)  # bridge, desk-api, supervisor: reached only through Caddy / loopback


def host_arg() -> str:
    if len(sys.argv) > 1 and sys.argv[1] not in ("-h", "--help"):
        return sys.argv[1].strip()
    return (os.environ.get("VPS_HOST") or "").strip()


def tcp(host: str, port: int) -> str:
    s = socket.socket()
    s.settimeout(5)
    try:
        r = s.connect_ex((host, port))
        return "open" if r == 0 else f"closed {r}"
    except Exception as e:
        return f"{type(e).__name__}: {e}"
    finally:
        s.close()


def http(url: str, timeout: float = 8) -> str:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            raw = r.read()[:800]
            try:
                body = json.loads(raw.decode("utf-8", "replace"))
                sc = body.get("scanner") or {}
                return (
                    f"{r.status} connected={body.get('connected')} mode={body.get('mode')} "
                    f"variant={sc.get('scanner_variant')} tp={sc.get('short_tp_pct')} "
                    f"min24={sc.get('min_pct_24h')} max24={sc.get('max_pct_24h')} "
                    f"hedges={sc.get('recovery_hedges_enabled')} exec={sc.get('can_execute')} "
                    f"block={sc.get('exec_block')}"
                )
            except Exception:
                return f"{r.status} {raw[:200]!r}"
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def main() -> int:
    host = host_arg()
    if not host:
        print("Usage: python deploy/contabo/probe-host.py CONTABO_IP")
        return 1
    print(f"=== TCP {host} ===")
    fail = 0
    for p in PUBLIC_PORTS:
        state = tcp(host, p)
        print(f"TCP {p}: {state}")
    for p in MUST_BE_CLOSED:
        state = tcp(host, p)
        flag = "OK closed" if state.startswith("closed") else f"FAIL must stay loopback ({state})"
        print(f"TCP {p}: {flag}")
        if not state.startswith("closed"):
            fail = 1
    print("=== HTTP ===")
    https_host = host if not host.replace(".", "").isdigit() else host.replace(".", "-") + ".sslip.io"
    print("desk via HTTPS", http(f"https://{https_host}/download"))
    print("bridge health through desk proxy (401 = login required, good)", http(f"https://{https_host}/v1/binance/health"))
    return fail


if __name__ == "__main__":
    raise SystemExit(main())
