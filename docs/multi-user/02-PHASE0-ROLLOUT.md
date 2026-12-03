# Phase 0 — security fixes on the single account: what changed and how to roll out

Status: built and tested locally on 2026-12-03. **Not deployed, not committed.** Target: the testnet desk first.
Strategy, entry/exit rules, sizing and execution are unchanged. `git diff` on `momentum_scanner.py`, `frozen_strategy.py`, `leverage_policy.py`, `execution_engine.py`, `binance_connector.py` and `strategy_guards.py` is empty.

## What changed

| Finding | Fix | Files |
|---|---|---|
| S1: one shared `DESK_API_KEY` in the APK unlocks `/v1/binance/*` | desk-api requires a **user access JWT for a user on the owner allowlist**, for HTTP and WebSocket. The shared key works only while `BINANCE_ROUTE_AUTH=owner_jwt_or_desk_key`. | `backend/src/binanceAccess.ts` (new), `backend/src/server.ts`, `backend/src/binanceWsProxy.ts` |
| S1 (app) | The app sends the signed-in user's JWT as `X-User-Token` (HTTP) or `access_token=` (WebSocket), and keeps sending the desk key during the rollout window. | `frontend/lib/userAccessToken.js`, `frontend/lib/wsAuth.js` (new), `frontend/contexts/AuthContext.js`, `frontend/broker/binanceFuturesApi.js`, `binanceScannerApi.js`, `binanceTickStream.js` |
| S2: no `DESK_API_KEY` meant routes open to the LAN | With no key, desk routes answer **loopback callers outside production only**. (Production already refused to start without a key.) | `backend/src/server.ts`, `binanceAccess.ts` |
| S3: "encrypted" session file was base64 + HMAC | **AES-256-GCM**, key derived by HKDF from `SESSION_ENC_KEY` (≥ 32 chars), no fallback key. Without the key nothing is written. An old v1 file is read once and rewritten encrypted. Logout overwrites the file before deleting it. | `binance_trading_system/python/session_store.py`, `requirements.txt` (+`cryptography`) |
| S4: API key permissions never checked | Before a **mainnet** key is used (login, session restore, env attach), read `/sapi/v1/account/apiRestrictions`. Refuse the key when **withdrawals are enabled** or Futures is off, or when the check fails (fail closed). A missing IP whitelist is a warning, or a refusal with `BINANCE_REQUIRE_IP_RESTRICT=1`. Testnet/paper skip it, because the endpoint is mainnet-only. | `api_key_policy.py` (new), `main.py` |
| Visibility | `/health` → `security: {session_encryption, key_id, api_key_check}`. No secrets. desk-api logs its auth mode at boot and warns when the owner allowlist is empty. | `main.py`, `server.ts` |

## Test evidence (local, 2026-12-03)

- `python run_all_tests.py`: **24/24 passed**. That's the 22 existing files plus `test_session_store.py` (5 tests) and `test_api_key_policy.py` (7 tests).
- `npm run test:binance-access` (backend): **20/20 passed**. Covers: owner JWT allowed; non-owner, garbage or expired JWT denied; shared key denied in strict mode and allowed in rollout mode; empty allowlist denies everyone; no key → loopback dev only; production + no key → denied.
- Bridge boot smoke (paper mode, temp data dir): starts clean, `/health` shows `aes-256-gcm`, `/api/attach` 200.
- The backend type check shows only the 3 errors that were already there (`broker/binanceFuturesApi.ts`).
- The 120-day tick backtest of the live logic, re-run the same day, is identical trade for trade to the previous run (live 180 s feed: +$158.75, PF 1.03). Phase 0 doesn't touch the strategy.

Not yet tested: a real mainnet key against the restrictions endpoint. The desk is on testnet, where the check is skipped by design.

## Rollout order (testnet desk)

1. **Before deploying, on the server, add to `/etc/bilshenz.env`:**
   - `SESSION_ENC_KEY=<new 48-char random string>`. Keep a copy in your password manager; losing it only means logging in again.
   - `BINANCE_OWNER_EMAILS=<the email you sign in to the app with>`
   - `BINANCE_ROUTE_AUTH=owner_jwt_or_desk_key`
   - `BINANCE_REQUIRE_IP_RESTRICT=0`
2. `pip install -r requirements.txt` in the bridge venv (adds `cryptography`).
3. Deploy the bridge and desk-api. Restart both. Check:
   - bridge `/health` → `security.session_encryption = aes-256-gcm`
   - the bridge log shows `legacy Binance session migrated to AES-256-GCM` once
   - the desk-api log shows `auth mode=owner_jwt_or_desk_key`
4. Build and install the new APK. Sign in with the owner email. Confirm the scanner, positions and closes work.
5. Switch to strict: `BINANCE_ROUTE_AUTH=owner_jwt`, restart desk-api. Old APKs and anyone holding only the desk key now get 401.
6. **Rotate `DESK_API_KEY`**: the old value is in every APK ever built.
7. Before any mainnet key: in Binance API management, make sure withdrawals are **off** and the key is restricted to the server IP. Then set `BINANCE_REQUIRE_IP_RESTRICT=1`.

## Rollback

- Auth: set `BINANCE_ROUTE_AUTH=owner_jwt_or_desk_key`, restart desk-api. Old APKs work again.
- Bridge: redeploy the previous commit. A v2 session file isn't readable by old code, so the old code ignores it and you log in again from the app. No positions are affected; reconcile adopts them on start.
