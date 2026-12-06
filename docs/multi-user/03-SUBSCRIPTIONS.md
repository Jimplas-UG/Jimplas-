# 03 — Subscriptions and membership (sandbox-only build)

Status, 2026-12-04: built and tested against a real PostgreSQL. **No real money moves.** Owner decisions:

- Build now, launch later. Real payments wait for legal advice and a forward-profitable strategy.
- Payment provider not chosen yet. The code uses a provider-neutral interface plus a sandbox simulator.
- Expiry policy: an expired or suspended membership opens nothing new. The bot keeps managing TP and stop on open positions, and the user can still view and close them.

The trading strategy is untouched. Enforcement is a separate access layer in desk-api, in front of the bridge.

## Plans

| id | duration | price |
|---|---|---|
| monthly | 1 month | UGX 150,000 |
| quarterly | 3 months | UGX 400,000 |
| annual | 12 months | UGX 1,500,000 |

USDT prices are fixed per plan, with no live currency conversion. The seeded values are **placeholders** (about UGX 3,700 per USDT) that must be confirmed before launch:

| id | USDT |
|---|---|
| monthly | 40.00 |
| quarterly | 108.00 |
| annual | 405.00 |

Admins change UGX prices with `PUT /v1/admin/billing/plans/:id`, and USDT prices with `PUT /v1/admin/billing/plans/:id/prices/USDT {"price": "40.00"}`. A price change applies only to new checkouts; past payments keep the amount they were charged.

## Flow

1. The user registers and verifies their email or phone. Unverified accounts can't pay.
2. `POST /v1/billing/checkout` with `{plan_id, msisdn, network: mtn|airtel}` and an `Idempotency-Key` header.
   - The server creates a `pending` payment with a unique reference and asks the provider to push a prompt to the phone.
   - Repeating the same key returns the same payment.
   - A second checkout while one is pending gets 409.
3. The user approves on their phone. The provider calls `POST /v1/billing/callback/:provider`.
4. The callback is treated only as a hint:
   - The signature is checked against the raw body. A bad signature gets 401 and is logged.
   - The event id is de-duplicated. A repeat returns 200 and does nothing.
   - The server then asks the provider for the status of **our** reference and checks amount and currency against the stored payment. Only that answer settles the payment.
   - A frontend "success" screen activates nothing.
5. On success the server adds a subscription period:
   - A purchase starts now.
   - A renewal starts when the current period ends.
   - One period per payment, enforced by a unique key, so duplicate or concurrent callbacks can't double-activate.
6. The user connects Binance and enables trading. Both are gated by the subscription when enforcement is on.

Payments left pending are re-checked with the provider, and expired after 30 minutes with no confirmation.

## Paying with USDT

Methods offered: `usdt_trc20` (TRON), `usdt_bep20` (BNB Smart Chain) and `binance_pay`. `USDT_NETWORKS` controls which of these users can pick.

1. `POST /v1/billing/checkout {plan_id, network: "usdt_trc20"}` with an `Idempotency-Key` header. No phone number is needed.
2. The response carries `instructions`:
   - `send_exactly`, for example "40.00"
   - `to`: a deposit address from the provider, or a Binance Pay link
   - `before`: the quote deadline, 60 minutes in the sandbox
   - a warning to use the right network, because USDT sent on another network is lost
3. The provider reports the transfer. The server re-checks it through `getStatus`, as with mobile money. A transaction hash pasted by a user proves nothing.

Rules applied by the server, on top of whatever the provider checks:

| Situation | Result |
|---|---|
| Less than the price arrives | Not activated. Flagged `underpaid`, and the amount received is stored. |
| More than the price arrives | Activated. The excess is logged as `payment_overpaid` so it can be refunded by hand. |
| No transaction hash reported | Not activated. |
| Same hash already used by another payment | Not activated. Flagged `tx_hash_reused`; a database unique index enforces it. |
| Too few confirmations | Stays pending. TRC20 needs 19 and BEP20 15 by default; set with `USDT_MIN_CONFIRMATIONS_<NETWORK>`. |
| Quote not paid | Expires 30 minutes after the deadline. |
| Transfer lands after the payment expired | Still activates when the provider reports it, so no money is kept without access. |

Amounts are stored in micro-USDT (6 decimals): 40 USDT is stored as 40000000. Revenue is reported per currency, with a `decimals` field.

**Provider options, not chosen yet:**
- A Binance Pay merchant account fits users who already hold USDT on Binance. Transfers are internal, so there are no network fees.
- A crypto payment processor gives per-payment TRC20/BEP20 addresses.
- An own chain watcher: the most control, but you would hold the keys and the funds.

**Legal:** the Bank of Uganda has not licensed crypto payments. Accepting USDT for a trading tool needs the same legal advice as the rest of the launch, and more.

## Data (backend/migrations/001_billing.sql, 002_usdt.sql)

| Table | Holds |
|---|---|
| plans | The three plans above, with their prices. |
| payments | One row per payment attempt. Status is pending, succeeded, failed, reversed or expired. Phone numbers are stored masked. USDT rows also hold the address, deadline, transaction hash, amount received and confirmations. |
| plan_prices | USDT prices per plan. |
| subscriptions | One row per user. Status is pending, active, expired, suspended or cancelled. |
| subscription_periods | Renewal history: purchase, renewal and admin_extension rows. A reversed payment voids its period. |
| payment_events | Every callback received, whether it was valid, and what happened. |
| refunds | Refund and reversal records. |
| notices | Expiry notices: 7 days before, 1 day before, and on expiry. Each is queued once. |
| audit_log | Who did what. Append-only; a database trigger rejects UPDATE and DELETE. |

Expiry is always recomputed from the periods that haven't been reversed. Users have no route that sets dates, status, or "paid".

## Access rule

Trading is allowed when the user has a non-reversed period covering now and the membership isn't suspended or cancelled. Access is checked by date on every request, so it doesn't depend on the expiry job having run.

These requests are blocked when access is missing (`SUBSCRIPTIONS_ENFORCED=1`). They return 402 `trading_not_allowed`:

- New order: `POST /api/order`
- Arming automation: `POST /api/scanner/exec` without `enabled:false`
- Config change: `POST /api/scanner/risk`
- Connecting Binance: `POST /api/login` and `/api/attach`

Always allowed: halting automation, closing positions, and every read.

If the billing database is down, entries fail closed with 503. Closes never touch billing, so they still work.

For automated entries, a watcher checks the owner's access every 60 s. When access lapses, it sends the bridge's existing `/api/scanner/exec {enabled:false}`. That stops new entries; exits keep running. The watcher never closes positions and never re-arms trading; the user starts it again after renewing. Every halt is written to the audit log. Phase 3 workers will run the same check per account.

## Admin API (`ADMIN_EMAILS`)

- **Subscribers and payments:**
  - `GET subscribers?status=`
  - `GET payments?status=`
  - `GET expiring?days=7`
  - `GET revenue?from&to` (gross, refunded and net per plan and month, Africa/Kampala time)
  - `GET audit?limit&user_id`
- **Subscription actions:** `POST subscriptions/:userId/extend|suspend|reactivate|cancel`. A reason is required; extensions are 1–366 days.
- **Payments:**
  - `POST payments/:id/verify` asks the provider again; an admin can't just mark a payment paid.
  - `POST payments/:id/refund` records a refund and removes the paid time.
- **Plans:** `GET plans`, `PUT plans/:id`
- **Sandbox only, never in production:** `POST sandbox/complete {reference, outcome}`

All paths are under `/v1/admin/billing/`. Every admin action is in the audit log.

## Environment

| Variable | Default | Meaning |
|---|---|---|
| DATABASE_URL | empty | PostgreSQL. On Contabo: `postgres://bsv3:…@127.0.0.1:5432/bsv3`, data in /var/lib/postgresql/16/main. Empty means billing returns 503. |
| PAYMENTS_PROVIDER | sandbox | Active provider. |
| USDT_PAYMENTS_PROVIDER | sandbox | Provider for USDT. It can differ from the mobile money provider. |
| USDT_NETWORKS | all three | USDT methods offered. |
| USDT_MIN_CONFIRMATIONS_USDT_TRC20 / _BEP20 | 19 / 15 | Confirmations required before a transfer counts. |
| SANDBOX_WEBHOOK_SECRET | — | HMAC secret for sandbox callbacks, at least 16 characters. |
| PAYMENTS_LIVE_ENABLED | 0 | Must be 1 before any real provider will load. **Stays 0** until a new owner decision. |
| SUBSCRIPTIONS_ENFORCED | 0 | 1 turns on the trading gate and the watcher. |
| SUBSCRIPTION_EXEMPT_EMAILS | empty | Accounts treated as paid, such as the operator. |
| ADMIN_EMAILS | empty | Billing admins. |

Migrations run automatically when desk-api starts. They use an advisory lock and record applied files in `schema_migrations`.

## Tests

```
cd backend
TEST_DATABASE_URL=postgres://user@127.0.0.1:5432/bsv3_test npm run test:billing
```

The test **drops the schema** of that database, and it refuses to run unless the database name contains "test". It runs 90 checks, 22 of them for USDT:

- Successful, failed, mismatched and abandoned payments.
- Duplicate and concurrent callbacks, and forged callbacks.
- A signed callback that claims success before the provider confirms.
- Renewal stacking, expiry, and notices.
- Suspension and reactivation; reversal and refund.
- Admin extension; audit-log immutability; price changes.
- Revenue figures.
- HTTP authorization: cross-user reads get 404, non-admins get 403.
- The trading gate on every entry route: closes and reads stay open, and blocked calls never reach the bridge.
- The watcher: it halts but never closes or re-arms, and doesn't crash when the bridge is down.
- Failing closed when the database is down.
- USDT: exact, under- and over-payment, confirmations, hash reuse, a missing hash, Binance Pay, quote expiry and late transfers, price changes, revenue.

## Still to do before launch

1. Confirm the USDT prices and choose a USDT provider (Binance Pay merchant or a processor).
2. Choose a provider, for example an aggregator that covers MTN MoMo and Airtel Money. Implement `PaymentProvider` for it: initiate, verifyCallback, getStatus. Test it in the provider's sandbox.
3. Get legal advice: selling access to an automated trading tool in Uganda.
4. Build the user screens: plans, checkout and polling, membership status. Build the admin web dashboard on the admin API.
5. Send expiry notices by email or SMS. Today they are only queued in `notices`.
6. Phase 1: move users into Postgres and replace `ADMIN_EMAILS` with roles.
7. Turn on `SUBSCRIPTIONS_ENFORCED=1` only once the owner's account is exempt or paid, or the live bot will halt itself.
