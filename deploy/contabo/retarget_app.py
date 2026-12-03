#!/usr/bin/env python3
"""Point the phone app at the Contabo server. The IP is baked into the build, so rebuild afterwards.

  python deploy/contabo/retarget_app.py NEW_IP            # preview
  python deploy/contabo/retarget_app.py NEW_IP --apply
"""
from __future__ import annotations

import ipaddress
import sys
from pathlib import Path

OLD_IPS = ("159.223.29.223", "68.183.35.165")
ROOT = Path(__file__).resolve().parents[2]
FILES = (
    "frontend/app.json",
    "frontend/eas.json",
    "frontend/components/OnboardingGate.js",
    "frontend/.env",
    "frontend/.env.local",
)


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    new_ip = str(ipaddress.IPv4Address(sys.argv[1]))
    apply = "--apply" in sys.argv[2:]
    total = 0
    for rel in FILES:
        path = ROOT / rel
        if not path.is_file():
            continue
        data = path.read_bytes()
        n = 0
        out = data
        for old in OLD_IPS:
            c = out.count(old.encode())
            if c:
                out = out.replace(old.encode(), new_ip.encode())
                n += c
        print(f"{rel}: {n} replacement(s)")
        total += n
        if apply and n:
            path.write_bytes(out)
    if apply:
        print(f"Applied {total} replacement(s). Rebuild the APK.")
    else:
        print("Preview only. Add --apply to write.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
