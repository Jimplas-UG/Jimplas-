# Multi-trader Binance connect — v1 (Option B workers)

Status: **built locally**. APK path: install → create account → paste **your** Binance keys.
`MULTIUSER_ENABLED` defaults **on**. Owner JWT still uses the singleton `:8766` desk; every other signed-in phone gets an isolated worker. Set `MULTIUSER_ENABLED=0` to restore owner-only. Strategy files are not modified. Date: 2026-12-06.

## Audit (what the live desk still is)

The Phase 0 owner-JWT and AES-GCM session work is already in the tree. It does **not** let a second trader keep their own key.

| Fact | Evidence |
|---|---|
| One connector, one session file | `main.py` module globals; `save_binance_session` overwrites the same path |
| Last `POST /api/login` wins | `test_multi_trader_connect.py` — trader B replaces A |
| One `InstanceLock` per host path | two processes on the same `BRIDGE_LOCK_FILE` → exit 3 |
| One pair slot per process | `pair_gate` is a module singleton |
| `/v1/binance/*` is owner-only | `checkBinanceAccess` denies `not_account_owner` |
| Two `SCANNER_EXEC=1` on one API key is forbidden | capital-lock / execution_guard |

Option A (split scanner + in-process accounts) would rewrite frozen strategy. **Rejected.**

Option B: one **worker process per trader**, same `main.py`, own env/files/lock/listenKey. Frozen knobs stay `$100 / 5×10 / 50-40-40 / band_20_40 / TP10-SL8 / hedges off`.

Deferred (full Phase 3): shared market-data IPC, Postgres RLS, KMS, per-user risk overlay. File registry is enough for connect.

## v1 behaviour

```
phone APK  → sign in (JWT) → desk-api :8791/v1/binance
                               │  owner JWT     → existing :8766 singleton desk
                               │  other JWT     → supervisor :8770
                               │                  spawn main.py on 127.0.0.1:18701+
                               │                  own session / lock / risk files
                               └── never talk to :8766 from the APK (that overwrites keys)
```

- Duplicate API-key fingerprint (SHA-256 of the key) is refused. Two traders cannot attach the same Binance key.
- Workers bind **127.0.0.1** only. `SCANNER_EXEC=0` until an operator arms that worker.
- Logout stops that worker. Supervisor restart does not auto-respawn (reconnect from the app).
- Same AES-256-GCM session format, one file per user under `MULTIUSER_DATA_DIR/accounts/<id>/`.

## Enable (operator)

1. `SESSION_ENC_KEY` already set (Phase 0).
2. Keep the singleton `:8766` bridge running for **your** owner desk.
3. Start supervisor: `python multiuser_api.py` (or `start-multiuser-supervisor.ps1`) on `127.0.0.1:8770`.
4. Rebuild the APK so Binance calls go to `:8791/v1/binance` (not `:8766`).
5. Traders: download APK → create account → Profile → paste **their** Futures key.

Do not run two `SCANNER_EXEC=1` workers against one Binance key. Personal workers stay `SCANNER_EXEC=0` until armed.

## Tests

- `python test_multi_trader_connect.py` — singleton still overwrites (legacy contract).
- `python test_multiuser_workers.py` — two dummy workers, isolated sessions, duplicate key refused.
- `npx tsx scripts/test-binance-access.ts` — owner-only when flag off; verified JWT when flag on.
