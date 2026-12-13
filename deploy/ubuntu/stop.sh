#!/usr/bin/env bash
set -euo pipefail
systemctl stop bilshenz-desk-api bilshenz-multiuser-supervisor bilshenz-binance-api bilshenz-forward-bot bilshenz-watchdog 2>/dev/null || true
echo "Stopped Bilshenz services."
