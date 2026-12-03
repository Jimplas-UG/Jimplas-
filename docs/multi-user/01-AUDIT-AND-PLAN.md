# BSV3 multi-user upgrade — architecture audit and implementation plan

Status: **plan for review. No code has been changed.**
Base commit: `582397e` (band_20_40 live short). Date: 2026-12-03.

This covers deliverables 1–3 (audit, design, database migration plan). It also sets the order, the gates and the tests for deliverables 4–10. Section 9 lists the decisions the owner must make before Phase 1 starts.

---

## 1. Existing architecture audit

### 1.1 Components that run in production

| Component | Path | Runtime | Role |
|---|---|---|---|
| Binance bridge | `binance_trading_system/python/main.py` | FastAPI, port 8766, systemd `bilshenz-binance-api` / Docker `binance-api` | The trading engine. Holds one Binance connection and runs the scanner, execution, reconcile and streams. |
| Strategy | `momentum_scanner.py` (4,198 lines) | in the bridge process | Detects signals **and** holds the account state: positions, cooldowns, partition, one-trade slot, recovery legs. |
| Binance client | `binance_connector.py` (4,581 lines) | in the bridge | Signed REST, rate-limit and 418/429 cooling, order placement, close paths, positions cache. |
| Execution | `execution_engine.py`, `execution_guard.py` | in the bridge | Idempotent `newClientOrderId`, retry/backoff, circuit breaker, `InstanceLock` (one bridge per host). |
| Streams | `scanner_stream.py` (`!miniTicker@arr`), `tick_stream.py`, `user_data_stream.py` (listenKey) | in the bridge | Market ticks for every USDT perpetual, plus the account's private events. |
| Reconcile | `position_manager.py`, `MomentumScanner.reconcile_from_exchange`, `require_startup_recovery` | in the bridge | Adopts exchange positions after a restart and blocks entries until they are reconciled. |
| Pair isolation | `pair_isolation.py` → module singleton `pair_gate` | in the bridge | One-pair gate. **Process-global.** |
| Credentials | `session_store.py` → `BINANCE_SESSION_FILE` | JSON file | Persists the single API key/secret. |
| Desk API | `backend/src/server.ts` | Node/tsx, port 8791, systemd `bilshenz-desk-api` | User auth (email/OTP/OAuth, scrypt, JWT, refresh tokens). Proxies `/v1/binance/*` to the bridge. |
| Users | `backend/auth/data/users.json` | JSON file (git-ignored) | 7 records. No roles. |
| Mobile app | `frontend/` (Expo) | Android APK / Expo Go | Desk UI: scanner, positions, history, calendar, bridge panel. |
| Watchdog | `deploy/watchdog.ts`, `deploy/contabo/watchdog.py` + timer | systemd | Restarts on health failure. |
| Deploy packs | `deploy/systemd`, `deploy/contabo`, `deploy/oracle`, `docker-compose.yml` | VPS | One host, `/etc/bilshenz.env`, data in `/var/lib/bilshenz` or `/data`. |

Product traded: **Binance USD-M Futures, hedge mode** (`dualSidePosition=true` is enforced by `ensure_hedge_mode`), isolated leverage, USDT perpetuals only. Testnet and mainnet are both supported; the live desk has been on testnet.

### 1.2 How state is held today (why this is single-user)

All account state lives in one process, in module globals and env-derived paths:

- `connector`, `pos_mgr`, `momentum_scanner`, `user_data_stream` are module-level singletons in `main.py`.
- `pair_gate` (`pair_isolation.py:282`) and `paper_store` (`paper_simulator.py:277`) are module singletons.
- State files come from env at import: `SCANNER_RISK_CONFIG_PATH` → `RISK_CONFIG_PATH`, `scanner-cooldowns.json` next to it, `BINANCE_SESSION_FILE`, `BRIDGE_LOCK_FILE`.
- Switches are read once at import (`SCANNER_RECOVERY_HEDGES`, `SCANNER_VARIANT`, …). `main.py` mutates `os.environ["SCANNER_EXEC"]` if the frozen contract check fails.
- The partition is **locked to $100** (`_force_locked_partition_usd`), and that lock is part of the frozen strategy contract (`frozen_strategy.py`).

**Consequence:** account state can't be safely shared inside one process. It **can** be isolated with no strategy edits by running one bridge process per account, each with its own env, data directory and credentials. That is the core of the design below.

### 1.3 Security findings (current system)

| # | Severity | Finding | Where |
|---|---|---|---|
| S1 | **High** | Every caller of `/v1/binance/*` is authorized by one shared static `DESK_API_KEY` embedded in the app. User JWTs are not checked on trading routes. Any user (or anyone who extracts the key from the APK) can trade the single account. | `backend/src/server.ts:313` `authOk`, `:482` |
| S2 | **High** | If `DESK_API_KEY` is unset, `authOk` returns `true`: trading routes are open. | `server.ts:314` |
| S3 | **High** | `session_store.py` says "encrypted at rest", but the secret is **only base64 + HMAC-signed**, so it is readable by anyone who can read the file. The signing key falls back to `BRIDGE_TOKEN`, then to the hard-coded `"bilshenz-session-v1"`. | `session_store.py:26-48` |
| S4 | Medium | API key permissions are never checked: no check for withdrawals disabled or an IP restriction set. | `main.py:_attempt_binance_login` |
| S5 | Medium | The bridge token is forwarded as a single shared secret. There is no per-user identity at the bridge, so its audit logs can't attribute actions. | `binanceProxy.ts:35` |
| S6 | Medium | Users have no role model (no admin vs user). | `backend/src/auth/types.ts` |
| S7 | Low | Users and refresh tokens are kept in JSON files with no transactions or backup policy. | `backend/auth/data/` |
| S8 | Low | `deploy/scripts/` holds untracked operator dumps (`_auth.txt`, `_auth2.txt`, audit JSON). Not committed, but they sit in the working tree. | working tree |

S1–S3 must be fixed before a second account is connected, whatever else is decided.

### 1.4 Things that already work and must be kept

- Idempotent client order IDs and timeout lookup by `clientOrderId` (`binance_connector.py:2931`).
- 418/429 cooling and weight tracking (`rest_cooling_left`, `used_weight_1m`).
- Startup recovery gate: no entries until the exchange book is reconciled (`require_startup_recovery`).
- `InstanceLock` against two bridges on one key.
- Frozen-strategy contract check at boot (`verify_frozen_contract_or_raise`).
- The test suite (`run_all_tests.py`, ~30 `test_*.py`) and the tick-replay research harness.

---

## 2. Target architecture

```
                       ┌──────────────────────────── control plane ───────────────────────────┐
 Expo app / admin web ─┤ desk-api (Node): auth, RBAC, accounts, configs, dashboards, audit log │
   (user JWT only)     │      │ Postgres (tenant-scoped)        │ KMS (key-encryption key)      │
                       └──────┼──────────────────────────────────┼──────────────────────────────┘
                              │ commands / status (signed, per account)
                       ┌──────▼───────────── supervisor (Python) ─────────────────────────────┐
                       │ starts/stops one worker per ACTIVE account, health, kill switches     │
                       └──────┬───────────────────────┬───────────────────────┬───────────────┘
                              │                       │                       │
  market-data service ───► worker acct A          worker acct B   ...   worker acct N
  (one per host: !miniTicker,   = today's bridge       = today's bridge
   24h maps, klines, exInfo)    unchanged strategy     unchanged strategy
   fan-out over local IPC       own creds, own data    own creds, own data
                                own listenKey stream   own listenKey stream
                                + per-user risk gate   + per-user risk gate
```

### 2.1 Shared strategy, isolated execution: the decision

Two ways to satisfy "shared signals, separate execution context per user":

| Option | How | Strategy code changed? | Isolation |
|---|---|---|---|
| A. Split the scanner into a signal service plus per-account executors | Extract entry detection out of `MomentumScanner`, rebuild positions, exits, cooldowns and slot per account | **Yes, heavily.** Exits, cooldowns, one-slot and recovery all read the account's own positions. | Logical (in-process) |
| **B. One worker process per account, shared market data (recommended)** | Run the existing bridge unchanged per account; feed every worker the same tick stream | **No.** Each worker runs the same frozen strategy on the same ticks. | OS process: separate memory, globals, files, credentials |

**Recommendation: B.**
- Entry detection is deterministic on the tick stream, so every worker produces the same signals. The regression test in §6.3 proves this.
- Everything that legitimately differs per account (fills, own exits, own cooldowns, own one-trade slot, balance) is computed inside that account's process. Nothing can leak through a shared object.
- The cost is CPU and RAM per account, about one bridge each; see the capacity note in §2.4.

### 2.2 What changes inside the bridge (non-strategy, minimal)

1. **Credentials from the vault, not the file.** A worker gets the decrypted key/secret over a one-shot local channel from the supervisor at start and holds them only in memory. `session_store.py` file persistence is disabled in multi-user mode; the legacy single-user mode keeps it until migrated.
2. **Market data from the shared service.**
   - Public REST calls are redirected to the market-data service cache: `ticker_24h_map`, `ticker_24h_volume_map`, `funding_rate_map`, `list_usdt_perpetual_symbols`, `bars_interval` for history seeding, and `exchangeInfo`.
   - `scanner_stream` reads ticks from local IPC instead of opening its own `!miniTicker@arr`.
   - Same data, same format. Signed account calls stay in the worker.
3. **Per-user risk gate.** It wraps **entry** submissions only. Exits, stops and closes are never blocked. Checks:
   - account trading status
   - global kill switch
   - daily realized+unrealized loss limit
   - max open positions
   - max daily trades
   - max notional
   - leverage cap
   - account verified within the last N minutes

   The defaults for the migrated legacy account are set so they never bind, which keeps today's behaviour identical.
4. **Per-account paths and lock.** `SCANNER_RISK_CONFIG_PATH`, the cooldown file, `BRIDGE_LOCK_FILE` and the log dir all live under `/var/lib/bilshenz/accounts/<account_id>/`. `InstanceLock` is keyed by account ID. A Postgres advisory lock covers the same account across hosts, which closes the gap the comment in `main.py:195` mentions.
5. **Status/command API.** The worker binds a Unix socket only, never a public port. The supervisor and desk-api talk to it with a per-worker token.
6. **Event outbox.** Order, fill (`ORDER_TRADE_UPDATE`), position (`ACCOUNT_UPDATE`) and risk events are written to Postgres with the `account_id`, idempotent on `(account_id, client_order_id, trade_id)`.

Nothing in `momentum_scanner.py`'s decision logic, thresholds, `frozen_strategy.py` or `leverage_policy.py` changes. The frozen-contract hash check stays and will catch any accidental edit.

### 2.3 Position size: needs an owner decision

The strategy contract locks the partition at **$100** (50/40/40 split, $250 short notional at 5x). The spec asks each context to "independently calculate position size". Two compliant readings:

- **Fixed (strategy-identical, recommended for v1):** every account trades the locked $100 partition. The per-user layer only decides **whether** to trade: balance must be enough, risk limits must allow it.
- **Scaled:** partition = f(user equity, user risk %). This changes sizing, which is part of the frozen contract. It's a strategy change and would need its own sign-off and regression baseline.

### 2.4 Binance constraints that shape the design

- **IP weight limit is shared.**
  - REST request weight (2,400/min on USD-M) is counted **per IP**, across all accounts on that IP. Signed calls count too.
  - With N workers on one IP, market data must be centralized (above) and each worker gets a REST budget.
  - Capacity per IP has to be measured in Phase 3, not assumed. More accounts than one IP can carry means more egress IPs, and every user must whitelist every IP.
- **Order rate limits are per account.** Unaffected.
- **API key checks at connect:**
  - `GET /sapi/v1/account/apiRestrictions` must show `enableWithdrawals=false` (reject otherwise), `enableFutures=true` and `ipRestrict=true` with the server IP listed.
  - `GET /fapi/v2/account` must succeed and the futures wallet must meet a minimum balance.
  - Position mode must be hedge mode, or the user must consent to switch it, and only while flat.
  - The key must also not be a different user's (same Binance UID): one Binance UID belongs to one platform account.
- **User-data streams:** one listenKey per account, kept alive every 30–50 min. Today's `user_data_stream.py` does this per process, so it carries over unchanged.

---

## 3. Credential management

- **Encryption:** AES-256-GCM envelope encryption.
  - Each credential gets a random 256-bit data key (DEK). The DEK encrypts `{api_key, api_secret}`.
  - The DEK is encrypted by a **key-encryption key (KEK) held in a managed KMS** (owner decision §9: AWS KMS, GCP KMS or HashiCorp Vault Transit).
  - AAD = `account_id ‖ connection_id ‖ kek_version`, so a ciphertext can't be moved to another row.
- **Storage:** `binance_connections.secret_ciphertext`, `dek_wrapped`, `kek_version`, `nonce`. The plaintext API key is never stored; only `api_key_fingerprint` (SHA-256) and the last 4 characters, for display.
- **Use:**
  - Only the supervisor can call KMS decrypt, through an IAM role scoped to that one action. desk-api can encrypt (on connect) but never decrypt.
  - Plaintext exists only in worker memory.
- **Rotation:** KEK rotation re-wraps DEKs in a background job (no plaintext touches disk); `kek_version` tracks it. Users rotate their Binance key by connecting a new one; the old row is revoked.
- **Revocation / deletion:**
  - Disconnect stops the worker. Then:
    - if the account is flat: wipe the ciphertext and DEK, and mark the row `revoked`
    - if positions are open: the user picks "close all and disconnect" or "disconnect, leave positions"
  - The audit row is kept without secret material.
- **Never logged:**
  - A log scrubber filter on every logger, Python and Node, redacts `api_key`, `secret`, `signature`, `listenKey` and `X-MBX-APIKEY`.
  - A test asserts that no secret appears in log output, error responses or crash dumps.
  - Admin APIs return the fingerprint and last 4 only.

---

## 4. Database and migration plan

**Store:** PostgreSQL 16 (owner decision §9). Every user-owned table carries `owner_user_id` and `account_id`.
- Isolation is enforced twice: by the backend authorization layer, and by **Postgres row-level security** keyed on a session variable `app.user_id` set per request.
- Admin uses a separate role that bypasses RLS only on non-secret views.

### 4.1 Tables

| Table | Key columns | Notes |
|---|---|---|
| `users` | `id uuid pk`, `email unique`, `role (user\|admin)`, `status`, `password_hash`, `mfa_secret_enc`, timestamps | Migrated from `users.json`. Admin requires MFA. |
| `refresh_tokens`, `otp_codes`, `email_tokens` | as today, `user_id fk` | Migrated from JSON. |
| `trading_accounts` | `id uuid pk` (**immutable**), `owner_user_id fk`, `label`, `environment (testnet\|mainnet)`, `trading_status (disabled\|verifying\|reconciling\|active\|paused\|emergency_stopped\|error)`, `binance_uid unique` | One per Binance futures account. `owner_user_id` and `id` never change (trigger rejects UPDATE). |
| `binance_connections` | `id`, `account_id fk`, `api_key_fingerprint`, `api_key_last4`, `secret_ciphertext`, `dek_wrapped`, `nonce`, `kek_version`, `permissions_json`, `ip_whitelist_ok`, `verified_at`, `status (active\|revoked)` | At most one active per account (partial unique index). |
| `trading_configs` | `account_id pk/fk`, `version`, `enabled`, `max_daily_loss_usd`, `max_open_positions`, `max_daily_trades`, `max_notional_usd`, `max_leverage`, `updated_by`, `updated_at` | Versioned; history in `trading_config_history`. Strategy parameters are **not** user-editable. |
| `signals` | `id`, `ts`, `symbol`, `event`, `strategy_hash` | Shared, not user-owned: written once by the market-data/signal log for regression and audit. |
| `orders` | `id`, `account_id`, `client_order_id`, `exchange_order_id`, `symbol`, `side`, `position_side`, `type`, `qty`, `price`, `status`, `reason`, `signal_id`, timestamps | `unique(account_id, client_order_id)` gives idempotency. |
| `executions` | `id`, `account_id`, `order_id fk`, `trade_id`, `qty`, `price`, `fee`, `realized_pnl`, `ts` | `unique(account_id, trade_id)`. Partial fills = several rows. |
| `positions` | `account_id`, `symbol`, `position_side`, `qty`, `entry_price`, `leverage`, `upnl`, `updated_at`, `source (stream\|reconcile)` | Current snapshot; `pk(account_id, symbol, position_side)`. |
| `trade_history` | `id`, `account_id`, `symbol`, `opened_at`, `closed_at`, `entry`, `exit`, `pnl`, `fees`, `exit_reason` | Built from executions. Replaces today's per-process history. |
| `risk_events` | `id`, `account_id`, `ts`, `kind`, `detail_json` | Limit hits, verification failures, emergency stops. |
| `audit_log` | `id`, `ts`, `actor_user_id`, `actor_role`, `account_id null`, `action`, `ip`, `detail_json` | Append-only (no UPDATE/DELETE grant). |
| `platform_flags` | `key pk`, `value`, `updated_by` | `multiuser_enabled`, `global_emergency_stop`, `new_entries_enabled`. |

### 4.2 Migration steps (reversible)

1. Create the schema (migration tool: `node-pg-migrate` or `sqitch`). No reads from it yet.
2. One-off import: `users.json` → `users` (keep the scrypt hashes) and the refresh/OTP/email tokens. Mark the owner's user `admin`.
3. Create `trading_accounts` row #1 for the existing live account, owned by the owner.
   - Its connection is created by **re-entering** the API key through the new connect flow. The old `session_store` file is not decrypted and moved, because it isn't really encrypted (S3).
4. Dual-write period: desk-api reads users from Postgres behind the flag `AUTH_STORE=pg`; the JSON files are kept read-only as the rollback source.
5. When the flag is stable for 7 days, archive the JSON files and delete them from the server.

Rollback: flip `AUTH_STORE=json`, then `multiuser_enabled=false`. The legacy single bridge never stopped running in Phases 1–3 (§7).

---

## 5. Risk management (per account, plus global)

| Control | Where | Behaviour |
|---|---|---|
| Account not verified (key check failed, IP not whitelisted, hedge mode off, KMS error) | supervisor + worker gate | Status becomes `error`; **no new entries**; exits keep running if the worker can still sign. |
| Daily loss limit | worker gate | Realized + unrealized PnL since 00:00 UTC ≤ −limit sets `paused` until the next UTC day or an admin/user reset. A risk event is logged. |
| Max open positions / max notional / max leverage | worker gate | Blocks the entry; logs a risk event. |
| Max daily trades | worker gate | Counts entries since 00:00 UTC. |
| Duplicate orders | existing clientOrderId + DB unique key | Client order ID = `hash(account_id, signal_id, leg)`, so retries can't double-fill. |
| Emergency stop (account) | desk-api → supervisor → worker | Blocks entries at once. Optional "flatten" uses the existing `close-all` path. Logged. |
| Global emergency stop | `platform_flags` read by every worker every tick-batch | Same, platform-wide. |
| Restart / outage | worker boot | Starts in `reconciling`: existing `require_startup_recovery` plus a fetch of open orders and positions, compared with the DB. Entries resume **only** after reconcile succeeds. Never auto-resumes past a mismatch, which needs a human ack. |

---

## 6. Test plan (release gate)

All on **Binance futures testnet** with at least three separate testnet accounts, plus fault injection against a local mock of the Binance REST/WS API.

### 6.1 Isolation and correctness

- Two or three accounts with different balances ($50, $500, $5,000) and different risk configs get the same signal. Each places only its own orders, sized and gated on its own state.
- Every order, execution and position row in the DB matches the account that placed it on the exchange (checked by Binance UID).
- One account hits its daily loss limit; the others keep trading.
- Emergency stop on A doesn't affect B. The global stop halts all.
- Simultaneous signal: N workers submit within the same second with no cross-talk and no shared-lock stalls.

### 6.2 Faults

- Bad key, revoked key, key with withdrawals enabled (must be rejected), key without IP whitelist (must be rejected).
- 429 and 418 responses: cooling per IP, other accounts not starved of exits.
- WS disconnects (market and user-data), listenKey expiry.
- Partial fills, order rejections (`-2019` margin, `-4164` notional, `-1111` precision), timeouts with an unknown order state (lookup by client order ID).
- Duplicate signals and replayed events: still exactly one order.
- Kill -9 a worker with open positions: restarts into `reconciling`, adopts positions, no duplicate entries.
- Supervisor restart, Postgres restart, KMS unavailable: workers keep exits running and block entries.

### 6.3 Strategy regression (proves "strategy unchanged")

- Record 7+ days of real tick streams (the tick-replay data already on disk works).
- Replay through today's single bridge (paper mode) and through a multi-user worker (paper mode). Assert **identical** signal events (symbol, timestamp, event type) and identical paper orders for an account with the same balance and non-binding limits.
- `frozen_strategy` hash unchanged; full `run_all_tests.py` green.

### 6.4 Security

- Authorization tests on every desk-api route: user A's token on B's `account_id` returns 404 (not 403, to avoid leaking existence).
- RLS tests directly in SQL.
- Secret-leak scan of logs, error bodies, crash dumps, admin APIs and the app bundle.
- JWT expiry/refresh/revocation tests. Admin MFA enforced.
- A dependency audit (`pip-audit`, `npm audit`) and a written security audit report (deliverable 9).

Production readiness is claimed only with these results attached.

---

## 7. Delivery phases

Each phase ends with its tests green and a go/no-go from the owner. The existing single-user bridge keeps running unchanged until Phase 5.

| Phase | Scope | Exit gate |
|---|---|---|
| **0. Hardening (now, needed regardless)** | Fix S1 (JWT on trading routes, owner-only until multi-user), S2 (fail closed if no key), S3 (real AEAD for the session file), S4 (reject withdrawal-enabled keys). | Existing account works; tests added. |
| **1. Data and auth** | Postgres, schema, RLS, users migration, roles, admin MFA, audit log, `AUTH_STORE` flag. | Auth tests, migration rehearsal and rollback rehearsal. |
| **2. Vault and connect flow** | KMS envelope encryption, connect/verify/disconnect/rotate APIs, permission and IP checks, log scrubber. | Leak scan clean; bad-key matrix passes. |
| **3. Workers** | Market-data service and IPC, supervisor, per-account worker (bridge in worker mode), risk gate, outbox, reconcile-before-resume. Capacity measurement per IP. | §6.1–6.3 on testnet with 3 accounts; regression identical. |
| **4. Dashboards** | User account screens in the Expo app (status, balance, equity, positions, orders, exposure, daily PnL, history, risk usage, warnings). Admin web view (platform health, connection states, worker health, errors; no secrets). | Authorization tests; UI review. |
| **5. Rollout** | Flag `multiuser_enabled` on testnet, then the owner's mainnet account moved to a worker, then invited users one at a time. Monitoring/alerting (worker down, reconcile mismatch, limit hit, 418), nightly Postgres backups with a tested restore. | §6.4 report and 14 days on testnet with no isolation defect. |

Rough size: Phases 0–2 about 2–3 weeks, Phase 3 about 3–4 weeks, Phase 4 about 2–3 weeks, plus testing. This is an estimate before the owner decisions in §9, not a commitment.

### Rollback (every phase)

- `platform_flags.multiuser_enabled=false` stops all workers' **entries** and hands the owner's account back to the legacy bridge after a flat check or reconcile.
- The legacy systemd unit `bilshenz-binance-api` and its env stay installed until Phase 5 has run 30 days.
- DB migrations are additive. Each has a written down-migration, rehearsed on a copy.

---

## 8. Risks the owner should weigh before building

1. **The strategy has no validated edge.**
   - Tick-level replay of the current band_20_40 logic over 120 days (Jul 28 – Nov 24, as the bot runs with its 180 s 24h feed): **+$158.75 on 518 trades, PF 1.03, max drawdown $500.35, −$166.75 in the last 60 days.**
   - Connecting other people's money multiplies that risk; it doesn't reduce it. Recommendation: build on testnet, and don't onboard real third-party funds until the strategy shows a profit on a forward period it wasn't tuned on.
2. **Regulation.** Operating automated trading on other people's exchange accounts can be a regulated activity (portfolio management, copy-trading or investment advice), depending on where you and the users are. Get legal advice before inviting anyone who isn't you. This plan doesn't cover licensing, KYC or user agreements.
3. **Binance terms.** Third-party control of user API keys must comply with Binance's API terms. Binance's broker/link programme is the sanctioned route for platforms at scale.
4. **Single IP, single host.** One VPS is a single point of failure for every connected account. Phase 5 should add a standby host, with users whitelisting both IPs.

---

## 9. Decisions needed before Phase 1

| # | Decision | Recommendation |
|---|---|---|
| D1 | Who are the users? (your own accounts / friends and family / paying public) | Start with your own accounts only. It decides how much of §8.2 applies. |
| D2 | Position sizing (§2.3) | Fixed $100 partition for v1, as the strategy contract defines. |
| D3 | Database | **Decided:** PostgreSQL 16 on the Contabo host (`/var/lib/postgresql/16/main`), listening on 127.0.0.1 only, nightly off-host backups. Until Phase 1, all state lives in `/var/lib/bilshenz` (see `deploy/contabo/README.md`). |
| D4 | Managed key | A cloud KMS (AWS or GCP) if you're willing to hold a cloud account; otherwise HashiCorp Vault Transit on the host. |
| D5 | Host | **Decided:** Contabo (Germany) replaces DigitalOcean. Add a second host for standby before mainnet users. |
| D6 | Admin dashboard | A web page served by desk-api (not in the mobile app). |
| D7 | Start with Phase 0 now? | Yes. S1–S3 are live security gaps on today's single account. |
