#!/usr/bin/env python3
"""Point the phone app at a server over HTTPS. The URL is baked into the build, so rebuild afterwards.

  python deploy/contabo/retarget_app.py 169.58.207.186          # preview (IP -> 169-58-207-186.sslip.io)
  python deploy/contabo/retarget_app.py app.example.com --apply  # your own domain
Never writes keys or tokens into the app config; build-apk.sh injects the desk key at build time.
"""
from __future__ import annotations

import ipaddress
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
JSON_FILES = ("frontend/app.json", "frontend/eas.json")
URL_KEYS = {
    "deskApiUrl": "", "EXPO_PUBLIC_DESK_API_URL": "",
    "binanceApiUrl": "/v1/binance", "EXPO_PUBLIC_BINANCE_API_URL": "/v1/binance",
}


def https_base(target: str) -> str:
    try:
        return f"https://{str(ipaddress.IPv4Address(target)).replace('.', '-')}.sslip.io"
    except ValueError:
        if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", target.lower()):
            raise SystemExit(f"not an IPv4 or domain: {target}")
        return f"https://{target.lower()}"


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    base = https_base(sys.argv[1].strip())
    apply = "--apply" in sys.argv[2:]
    for rel in JSON_FILES:
        path = ROOT / rel
        text = path.read_text(encoding="utf-8")
        n = 0
        for key, suffix in URL_KEYS.items():
            text, c = re.subn(rf'("{key}"\s*:\s*)"[^"]*"', rf'\g<1>"{base}{suffix}"', text)
            n += c
        json.loads(text)
        print(f"{rel}: {n} URL(s) -> {base}")
        if apply:
            path.write_text(text, encoding="utf-8", newline="")
    print("Applied. Rebuild the APK (deploy/contabo/build-apk.sh)." if apply else "Preview only. Add --apply to write.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
