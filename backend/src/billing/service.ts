/**
 * Subscription engine. Rules (docs/multi-user/03-SUBSCRIPTIONS.md):
 * - A subscription becomes active only from a payment the provider confirms through getStatus(),
 *   matching our stored reference, amount and currency. A callback alone, or anything the app sends,
 *   never activates anything.
 * - One payment funds at most one period (unique payment_id). Duplicate callbacks are no-ops.
 * - Renewals stack: a new period starts when the current one ends.
 * - Access = a non-reversed period covers "now", and the membership is not suspended or cancelled.
 * - Users have no way to change dates; admins can, and every admin change is in audit_log.
 * - USDT: fixed admin-set prices (no FX), amounts in micro-USDT. The provider must report the transfer's
 *   hash; one hash funds one payment; under-payment never activates; confirmations are re-checked here.
 */
import { createHash, randomBytes } from 'node:crypto';
import type pg from 'pg';
import { audit, query, tx, type Queryable } from './db';
import {
  enabledCryptoNetworks, getProvider, isCryptoNetwork, isMobileNetwork, providerForNetwork,
  type Network, type ProviderStatus,
} from './providers';

export type SubStatus = 'pending' | 'active' | 'expired' | 'suspended' | 'cancelled';

export class BillingError extends Error {
  constructor(public readonly code: string, public readonly http: number, message?: string) {
    super(message ?? code);
  }
}

/* ------------------------------------------------------------------ clock (tests move it) */

let clockOffsetMs = 0;
export function now(): Date {
  return new Date(Date.now() + clockOffsetMs);
}
export function advanceClockForTests(ms: number): void {
  clockOffsetMs += ms;
}
export function resetClockForTests(): void {
  clockOffsetMs = 0;
}

/* ------------------------------------------------------------------ types */

export interface Plan {
  id: string;
  name: string;
  duration_months: number;
  price_amount: string; // bigint as text from pg
  currency: string;
  active: boolean;
  sort_order: number;
  prices?: { currency: string; amount: string; decimals: number; display: string }[];
}

export interface Payment {
  id: string;
  user_id: string;
  plan_id: string;
  amount: string;
  currency: string;
  provider: string;
  network: Network;
  msisdn_masked: string | null;
  reference: string;
  provider_tx_id: string | null;
  pay_to: string | null;
  pay_expires_at: Date | null;
  tx_hash: string | null;
  amount_received: string | null;
  confirmations: number | null;
  status: 'pending' | 'succeeded' | 'failed' | 'reversed' | 'expired';
  failure_reason: string | null;
  created_at: Date;
  succeeded_at: Date | null;
}

export interface Subscription {
  id: string;
  user_id: string;
  plan_id: string;
  amount: string;
  currency: string;
  status: SubStatus;
  starts_at: Date | null;
  expires_at: Date | null;
  payment_reference: string | null;
  suspended_at: Date | null;
  suspended_reason: string | null;
  cancelled_at: Date | null;
}

/* ------------------------------------------------------------------ plans */

export function currencyDecimals(currency: string): number {
  return currency === 'USDT' ? 6 : 0;
}

/** Minor units → "40.00" (USDT, 2 shown) or "150,000" (UGX). */
export function formatAmount(minor: string | number, currency: string): string {
  const d = currencyDecimals(currency);
  const n = BigInt(String(minor));
  if (!d) return `${n.toLocaleString('en-US')}`;
  const base = 10n ** BigInt(d);
  const whole = n / base;
  const frac = (n % base).toString().padStart(d, '0').replace(/0+$/, '').padEnd(2, '0');
  return `${whole.toLocaleString('en-US')}.${frac}`;
}

/** Whole-unit decimal string ("40", "40.5") → minor units, exact (no float). */
export function parseAmount(v: unknown, currency: string): bigint {
  const d = currencyDecimals(currency);
  const m = /^(\d{1,12})(?:\.(\d+))?$/.exec(String(v ?? '').trim());
  if (!m || (m[2] && m[2].length > d)) throw new BillingError('bad_price', 400);
  const minor = BigInt(m[1]) * 10n ** BigInt(d) + BigInt((m[2] ?? '').padEnd(d, '0') || '0');
  if (minor <= 0n) throw new BillingError('bad_price', 400);
  return minor;
}

export async function listPlans(activeOnly = true): Promise<Plan[]> {
  const plans = await query<Plan>(
    `SELECT id, name, duration_months, price_amount::text, currency, active, sort_order FROM plans
     ${activeOnly ? 'WHERE active' : ''} ORDER BY sort_order, id`,
  );
  const extra = await query<{ plan_id: string; currency: string; price_amount: string; active: boolean }>(
    `SELECT plan_id, currency, price_amount::text, active FROM plan_prices ${activeOnly ? 'WHERE active' : ''} ORDER BY currency`);
  const usdtOn = enabledCryptoNetworks().length > 0;
  for (const p of plans) {
    p.prices = [{ currency: p.currency, amount: p.price_amount, decimals: currencyDecimals(p.currency), display: formatAmount(p.price_amount, p.currency) }];
    for (const x of extra) {
      if (x.plan_id !== p.id || (activeOnly && x.currency === 'USDT' && !usdtOn)) continue;
      p.prices.push({ currency: x.currency, amount: x.price_amount, decimals: currencyDecimals(x.currency), display: formatAmount(x.price_amount, x.currency) });
    }
  }
  return plans;
}

/** Admin: set the fixed price of a plan in another currency (USDT). Applies to new checkouts only. */
export async function adminSetPlanPrice(adminId: string, planId: string, currency: string, price: unknown, active = true) {
  if (currency !== 'USDT') throw new BillingError('unsupported_currency', 400);
  const minor = parseAmount(price, currency);
  return tx(async (c) => {
    const plan = (await query<{ id: string }>('SELECT id FROM plans WHERE id = $1', [planId], c))[0];
    if (!plan) throw new BillingError('unknown_plan', 404);
    const before = (await query('SELECT price_amount::text, active FROM plan_prices WHERE plan_id = $1 AND currency = $2 FOR UPDATE',
      [planId, currency], c))[0] ?? null;
    const rows = await query<{ plan_id: string; currency: string; price_amount: string; active: boolean }>(
      `INSERT INTO plan_prices (plan_id, currency, price_amount, active, updated_at, updated_by) VALUES ($1, $2, $3, $4, $5, $6)
       ON CONFLICT (plan_id, currency) DO UPDATE SET price_amount = EXCLUDED.price_amount, active = EXCLUDED.active,
         updated_at = EXCLUDED.updated_at, updated_by = EXCLUDED.updated_by
       RETURNING plan_id, currency, price_amount::text, active`,
      [planId, currency, minor.toString(), active, now(), adminId], c);
    await audit(c, adminId, 'admin', 'plan_price_set', null, { plan_id: planId, currency, before, after: rows[0] });
    return { ...rows[0], display: formatAmount(rows[0].price_amount, currency) };
  });
}

/** Minimum confirmations we require before trusting a USDT transfer, on top of the provider's own rule. */
function minConfirmations(network: Network): number {
  const env = Number(process.env[`USDT_MIN_CONFIRMATIONS_${network.toUpperCase()}`]);
  if (Number.isInteger(env) && env >= 0) return env;
  return network === 'usdt_trc20' ? 19 : network === 'usdt_bep20' ? 15 : 0;
}

export async function adminUpsertPlan(
  adminId: string,
  plan: { id: string; name: string; duration_months: number; price_amount: number; currency?: string; active?: boolean; sort_order?: number },
): Promise<Plan> {
  if (!/^[a-z0-9_]{2,32}$/.test(plan.id)) throw new BillingError('bad_plan_id', 400);
  if (!Number.isInteger(plan.price_amount) || plan.price_amount <= 0) throw new BillingError('bad_price', 400);
  if (!Number.isInteger(plan.duration_months) || plan.duration_months < 1 || plan.duration_months > 36) {
    throw new BillingError('bad_duration', 400);
  }
  return tx(async (c) => {
    const before = await query<Plan>('SELECT * FROM plans WHERE id = $1 FOR UPDATE', [plan.id], c);
    const rows = await query<Plan>(
      `INSERT INTO plans (id, name, duration_months, price_amount, currency, active, sort_order, updated_by, updated_at)
       VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
       ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, duration_months = EXCLUDED.duration_months,
         price_amount = EXCLUDED.price_amount, currency = EXCLUDED.currency, active = EXCLUDED.active,
         sort_order = EXCLUDED.sort_order, updated_by = EXCLUDED.updated_by, updated_at = EXCLUDED.updated_at
       RETURNING id, name, duration_months, price_amount::text, currency, active, sort_order`,
      [plan.id, plan.name, plan.duration_months, plan.price_amount, plan.currency ?? 'UGX', plan.active ?? true,
        plan.sort_order ?? 0, adminId, now()],
      c,
    );
    await audit(c, adminId, 'admin', 'plan_upsert', null, { before: before[0] ?? null, after: rows[0] });
    return rows[0];
  });
}

/* ------------------------------------------------------------------ helpers */

export function normalizeMsisdn(raw: string): string {
  const d = String(raw ?? '').replace(/[\s\-+()]/g, '');
  const m = /^(?:256|0)?(7\d{8})$/.exec(d);
  if (!m) throw new BillingError('bad_msisdn', 400, 'Enter a Ugandan mobile number, e.g. 0772 123456');
  return `256${m[1]}`;
}

function maskMsisdn(msisdn: string): string {
  return `${msisdn.slice(0, 6)}***${msisdn.slice(-3)}`;
}

function newReference(): string {
  return `BSV3-${randomBytes(10).toString('hex').toUpperCase()}`;
}

async function lockSubscription(c: pg.PoolClient, userId: string, planId: string, amount: string, currency: string) {
  await query(
    `INSERT INTO subscriptions (user_id, plan_id, amount, currency, status) VALUES ($1, $2, $3, $4, 'pending')
     ON CONFLICT (user_id) DO NOTHING`,
    [userId, planId, amount, currency],
    c,
  );
  const rows = await query<Subscription>('SELECT * FROM subscriptions WHERE user_id = $1 FOR UPDATE', [userId], c);
  return rows[0];
}

/** Recompute dates and status from the periods. Call inside a transaction holding the row lock. */
async function recompute(c: Queryable, subId: string): Promise<Subscription> {
  const t = now();
  const rows = await query<Subscription>(
    `WITH p AS (
       SELECT min(starts_at) AS first_start, max(ends_at) AS last_end,
              bool_or(starts_at <= $2 AND ends_at > $2) AS covered
       FROM subscription_periods WHERE subscription_id = $1 AND reversed_at IS NULL)
     UPDATE subscriptions s SET
       starts_at = p.first_start,
       expires_at = p.last_end,
       status = CASE
         WHEN s.cancelled_at IS NOT NULL THEN 'cancelled'
         WHEN s.suspended_at IS NOT NULL THEN 'suspended'
         WHEN p.last_end IS NULL THEN 'pending'
         WHEN coalesce(p.covered, false) THEN 'active'
         ELSE 'expired' END,
       updated_at = $2
     FROM p WHERE s.id = $1
     RETURNING s.*`,
    [subId, t],
    c,
  );
  return rows[0];
}

/* ------------------------------------------------------------------ checkout */

export interface CheckoutInput {
  userId: string;
  userVerified: boolean;
  planId: string;
  msisdn?: string; // mobile money only
  network: string;
  idempotencyKey: string;
}

export async function startCheckout(input: CheckoutInput): Promise<Payment> {
  if (!input.userVerified) throw new BillingError('account_not_verified', 403, 'Verify your email or phone first');
  if (!/^[A-Za-z0-9_\-:.]{8,64}$/.test(input.idempotencyKey ?? '')) throw new BillingError('bad_idempotency_key', 400);
  const network = input.network as Network;
  const crypto = isCryptoNetwork(network);
  if (!crypto && !isMobileNetwork(network)) throw new BillingError('bad_network', 400);
  if (crypto && !enabledCryptoNetworks().includes(network)) throw new BillingError('network_disabled', 400);
  const msisdn = crypto ? null : normalizeMsisdn(input.msisdn ?? '');
  const provider = providerForNetwork(network);
  if (!provider) throw new BillingError('payments_unavailable', 503);

  const existing = await query<Payment>(
    'SELECT * FROM payments WHERE user_id = $1 AND idempotency_key = $2',
    [input.userId, input.idempotencyKey],
  );
  if (existing[0]) {
    if (existing[0].plan_id !== input.planId) throw new BillingError('idempotency_key_reused', 409);
    return existing[0];
  }

  const payment = await tx(async (c) => {
    const plan = (await query<Plan>(
      'SELECT id, name, duration_months, price_amount::text, currency, active FROM plans WHERE id = $1',
      [input.planId],
      c,
    ))[0];
    if (!plan || !plan.active) throw new BillingError('unknown_plan', 404);
    if (crypto) {
      const usdt = (await query<{ price_amount: string }>(
        `SELECT price_amount::text FROM plan_prices WHERE plan_id = $1 AND currency = 'USDT' AND active`, [plan.id], c))[0];
      if (!usdt) throw new BillingError('no_usdt_price', 400, 'This plan cannot be paid in USDT');
      plan.price_amount = usdt.price_amount;
      plan.currency = 'USDT';
    }
    const sub = await lockSubscription(c, input.userId, plan.id, plan.price_amount, plan.currency);
    if (sub.status === 'suspended') throw new BillingError('subscription_suspended', 403, 'Account suspended; contact support');
    const inFlight = await query<{ id: string }>(
      `SELECT id FROM payments WHERE user_id = $1 AND status = 'pending' AND (created_at > $2 OR pay_expires_at > $3)`,
      [input.userId, new Date(now().getTime() - 10 * 60_000), now()],
      c,
    );
    if (inFlight.length) throw new BillingError('payment_in_progress', 409, 'A payment is already waiting to be completed');
    const rows = await query<Payment>(
      `INSERT INTO payments (user_id, plan_id, amount, currency, provider, network, msisdn_masked, reference,
                             idempotency_key, created_at, updated_at)
       VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $10)
       ON CONFLICT (user_id, idempotency_key) DO NOTHING
       RETURNING *`,
      [input.userId, plan.id, plan.price_amount, plan.currency, provider.name, network, msisdn ? maskMsisdn(msisdn) : null,
        newReference(), input.idempotencyKey, now()],
      c,
    );
    if (!rows[0]) throw new BillingError('idempotency_race', 409);
    await audit(c, input.userId, 'user', 'checkout_started', input.userId, {
      payment_id: rows[0].id, plan_id: plan.id, amount: plan.price_amount, currency: plan.currency, network,
    });
    return rows[0];
  });

  // The provider call happens after the row is committed: a crash here leaves a pending payment that
  // reconcilePending() settles or expires. It never leaves money without a record.
  let init;
  try {
    init = await provider.initiate({
      reference: payment.reference,
      amount: Number(payment.amount),
      currency: payment.currency,
      msisdn,
      network,
      description: `BSV3 ${payment.plan_id} subscription`,
    });
  } catch (e) {
    init = { status: 'failed' as const, failureReason: `initiate error: ${e instanceof Error ? e.message : String(e)}` };
  }
  const ok = init as { payTo?: string; payExpiresAt?: Date };
  if (crypto && init.status === 'pending' && !ok.payTo) {
    init = { status: 'failed' as const, failureReason: 'provider returned no payment address' };
  }
  const updated = await query<Payment>(
    `UPDATE payments SET provider_tx_id = coalesce($2, provider_tx_id),
       status = CASE WHEN $3 = 'failed' AND status = 'pending' THEN 'failed' ELSE status END,
       failure_reason = coalesce($4, failure_reason), updated_at = $5,
       pay_to = coalesce($6, pay_to), pay_expires_at = coalesce($7::timestamptz, pay_expires_at)
     WHERE id = $1 RETURNING *`,
    [payment.id, init.providerTxId ?? null, init.status, init.failureReason ?? null, now(),
      ok.payTo ?? null, ok.payExpiresAt ?? null],
  );
  return updated[0];
}

/* ------------------------------------------------------------------ settlement */

export type SettleOutcome =
  | 'activated' | 'already_settled' | 'still_pending' | 'failed' | 'reversed' | 'mismatch'
  | 'unknown_reference' | 'anomaly_ignored' | 'expired';

/** Ask the provider for the truth about a reference and apply it. Safe to call any number of times. */
export async function settleByReference(reference: string, actor = 'system'): Promise<SettleOutcome> {
  const p = (await query<Payment>('SELECT * FROM payments WHERE reference = $1', [reference]))[0];
  if (!p) return 'unknown_reference';
  const provider = getProvider(p.provider);
  if (!provider) return 'still_pending';
  let status: ProviderStatus;
  try {
    status = await provider.getStatus(reference);
  } catch {
    return 'still_pending';
  }
  return applyProviderStatus(p.id, status, actor);
}

async function applyProviderStatus(paymentId: string, s: ProviderStatus, actor: string): Promise<SettleOutcome> {
  return tx(async (c) => {
    const p = (await query<Payment>('SELECT * FROM payments WHERE id = $1 FOR UPDATE', [paymentId], c))[0];
    const role = actor.startsWith('provider:') ? 'provider' : actor === 'system' ? 'system' : 'admin';
    if (s.reference !== p.reference) {
      await audit(c, actor, role, 'payment_anomaly', p.user_id, { payment_id: p.id, issue: 'reference_mismatch' });
      return 'mismatch';
    }
    switch (s.status) {
      case 'pending':
        return 'still_pending';
      case 'failed':
        if (p.status !== 'pending') {
          if (p.status === 'succeeded') {
            await audit(c, actor, role, 'payment_anomaly', p.user_id, { payment_id: p.id, issue: 'failed_after_success' });
          }
          return p.status === 'failed' ? 'already_settled' : 'anomaly_ignored';
        }
        await query(`UPDATE payments SET status = 'failed', failure_reason = $2, updated_at = $3 WHERE id = $1`,
          [p.id, s.failureReason ?? 'declined', now()], c);
        await audit(c, actor, role, 'payment_failed', p.user_id, { payment_id: p.id, reason: s.failureReason ?? 'declined' });
        return 'failed';
      case 'succeeded': {
        if (p.status === 'succeeded') return 'already_settled';
        if (p.status === 'reversed') return 'anomaly_ignored';
        const crypto = isCryptoNetwork(p.network);
        const flag = async (issue: string, why: string, extra: Record<string, unknown> = {}) => {
          await query(`UPDATE payments SET failure_reason = $2, amount_received = coalesce($4, amount_received), updated_at = $3 WHERE id = $1`,
            [p.id, why, now(), Number.isFinite(s.amount) ? String(s.amount) : null], c);
          await audit(c, actor, role, 'payment_anomaly', p.user_id, { payment_id: p.id, issue, ...extra });
          return 'mismatch' as const;
        };
        const got = BigInt(Math.trunc(Number(s.amount) || 0));
        const want = BigInt(p.amount);
        // Mobile money must match exactly. USDT may arrive with more than asked (kept, excess noted), never less.
        const amountOk = s.currency === p.currency && (crypto ? got >= want : got === want);
        if (!amountOk) {
          return flag(crypto && got < want ? 'underpaid' : 'amount_mismatch',
            `amount_mismatch: provider ${s.amount} ${s.currency}, expected ${p.amount} ${p.currency}`,
            { provider_amount: s.amount, provider_currency: s.currency });
        }
        let txHash: string | null = null;
        if (crypto) {
          txHash = String(s.txHash ?? '').trim();
          if (!/^[A-Za-z0-9_\-]{8,128}$/.test(txHash)) return flag('missing_tx_hash', 'provider confirmed without a transaction hash');
          const need = minConfirmations(p.network);
          if ((s.confirmations ?? 0) < need) {
            await query('UPDATE payments SET confirmations = $2, updated_at = $3 WHERE id = $1', [p.id, s.confirmations ?? 0, now()], c);
            return 'still_pending';
          }
          const reused = await query<{ id: string }>(
            `SELECT id FROM payments WHERE network = $1 AND lower(tx_hash) = lower($2) AND id <> $3`, [p.network, txHash, p.id], c);
          if (reused.length) {
            return flag('tx_hash_reused', `transaction already used by payment ${reused[0].id}`, { tx_hash: txHash, other_payment: reused[0].id });
          }
        }
        await query(
          `UPDATE payments SET status = 'succeeded', provider_tx_id = coalesce($2, provider_tx_id), failure_reason = NULL,
             succeeded_at = $3, updated_at = $3, tx_hash = $4, amount_received = $5, confirmations = $6 WHERE id = $1`,
          [p.id, s.providerTxId, now(), txHash, got.toString(), s.confirmations ?? null], c);
        if (got > want) {
          await audit(c, actor, role, 'payment_overpaid', p.user_id, {
            payment_id: p.id, excess: (got - want).toString(), currency: p.currency, note: 'refund the excess by hand if asked',
          });
        }
        await grantPaidPeriod(c, p, actor, role);
        return 'activated';
      }
      case 'reversed': {
        if (p.status === 'reversed') return 'already_settled';
        if (p.status !== 'succeeded') {
          await query(`UPDATE payments SET status = 'failed', failure_reason = 'reversed before settlement', updated_at = $2
                       WHERE id = $1 AND status IN ('pending', 'expired')`, [p.id, now()], c);
          return 'failed';
        }
        await reversePayment(c, p, 'reversal', 'provider reported a reversal', actor, role);
        return 'reversed';
      }
    }
  });
}

async function grantPaidPeriod(c: pg.PoolClient, p: Payment, actor: string, role: 'user' | 'admin' | 'system' | 'provider') {
  const plan = (await query<Plan>('SELECT id, duration_months FROM plans WHERE id = $1', [p.plan_id], c))[0];
  const sub = await lockSubscription(c, p.user_id, p.plan_id, p.amount, p.currency);
  const t = now();
  const prior = await query<{ last_end: Date | null; paid: string }>(
    `SELECT max(ends_at) AS last_end, count(*) FILTER (WHERE payment_id IS NOT NULL)::text AS paid
     FROM subscription_periods WHERE subscription_id = $1 AND reversed_at IS NULL`,
    [sub.id], c);
  const lastEnd = prior[0]?.last_end ? new Date(prior[0].last_end) : null;
  const start = lastEnd && lastEnd > t ? lastEnd : t;
  const kind = Number(prior[0]?.paid ?? 0) > 0 ? 'renewal' : 'purchase';
  await query(
    `INSERT INTO subscription_periods (subscription_id, kind, plan_id, starts_at, ends_at, payment_id, amount, currency, created_by)
     VALUES ($1, $2, $3, $4::timestamptz, $4::timestamptz + make_interval(months => $5::int), $6, $7, $8, $9)`,
    [sub.id, kind, plan.id, start, plan.duration_months, p.id, p.amount, p.currency, actor], c);
  await query(
    `UPDATE subscriptions SET plan_id = $2, amount = $3, currency = $4, payment_reference = $5,
       cancelled_at = NULL WHERE id = $1`,
    [sub.id, p.plan_id, p.amount, p.currency, p.reference], c);
  const after = await recompute(c, sub.id);
  await audit(c, actor, role, kind === 'purchase' ? 'subscription_activated' : 'subscription_renewed', p.user_id, {
    payment_id: p.id, reference: p.reference, plan_id: p.plan_id, starts_at: start, expires_at: after.expires_at,
  });
}

async function reversePayment(
  c: pg.PoolClient, p: Payment, kind: 'refund' | 'reversal', reason: string, actor: string,
  role: 'user' | 'admin' | 'system' | 'provider', providerRef: string | null = null,
) {
  await query(`UPDATE payments SET status = 'reversed', updated_at = $2 WHERE id = $1`, [p.id, now()], c);
  await query(
    `INSERT INTO refunds (payment_id, kind, amount, currency, reason, provider_ref, created_by)
     VALUES ($1, $2, $3, $4, $5, $6, $7) ON CONFLICT (payment_id, kind) DO NOTHING`,
    [p.id, kind, p.amount, p.currency, reason, providerRef, actor], c);
  const period = await query<{ subscription_id: string }>(
    `UPDATE subscription_periods SET reversed_at = $2 WHERE payment_id = $1 AND reversed_at IS NULL RETURNING subscription_id`,
    [p.id, now()], c);
  let after: Subscription | null = null;
  if (period[0]) {
    await query('SELECT id FROM subscriptions WHERE id = $1 FOR UPDATE', [period[0].subscription_id], c);
    after = await recompute(c, period[0].subscription_id);
  }
  await audit(c, actor, role, kind === 'refund' ? 'payment_refunded' : 'payment_reversed', p.user_id, {
    payment_id: p.id, reference: p.reference, amount: p.amount, reason, status_after: after?.status, expires_at: after?.expires_at,
  });
}

/* ------------------------------------------------------------------ callbacks */

export interface CallbackResult {
  http: number;
  outcome: SettleOutcome | 'bad_signature' | 'duplicate_event' | 'unknown_provider';
}

export async function handleCallback(
  providerName: string, rawBody: Buffer, headers: Record<string, string | string[] | undefined>,
): Promise<CallbackResult> {
  const provider = getProvider(providerName);
  if (!provider) return { http: 404, outcome: 'unknown_provider' };
  const notice = provider.verifyCallback(rawBody, headers);
  if (!notice) {
    const digest = createHash('sha256').update(rawBody).digest('hex').slice(0, 32);
    await query(
      `INSERT INTO payment_events (provider, provider_event_id, signature_ok, outcome) VALUES ($1, $2, false, 'bad_signature')
       ON CONFLICT DO NOTHING`, [provider.name, `unsigned:${digest}`]);
    return { http: 401, outcome: 'bad_signature' };
  }
  const ins = await query<{ id: string }>(
    `INSERT INTO payment_events (provider, provider_event_id, reference, signature_ok, outcome)
     VALUES ($1, $2, $3, true, 'received') ON CONFLICT (provider, provider_event_id) DO NOTHING RETURNING id`,
    [provider.name, notice.eventId, notice.reference]);
  if (!ins[0]) return { http: 200, outcome: 'duplicate_event' };
  const outcome = await settleByReference(notice.reference, `provider:${provider.name}`);
  await query('UPDATE payment_events SET outcome = $2 WHERE id = $1', [ins[0].id, outcome]);
  return { http: 200, outcome };
}

/** Background job: settle pending payments the provider has finished, expire abandoned ones. */
export async function reconcilePending(pendingTtlMs = 30 * 60_000): Promise<Record<string, number>> {
  const counts: Record<string, number> = {};
  const rows = await query<Payment>(
    `SELECT * FROM payments WHERE status = 'pending' AND created_at < $1 ORDER BY created_at LIMIT 200`,
    [new Date(now().getTime() - 60_000)]);
  for (const p of rows) {
    let outcome: SettleOutcome = await settleByReference(p.reference, 'system');
    // USDT: wait until the quote expires plus 30 minutes for slow confirmations. A transfer that lands later
    // still activates when the provider reports it (callback or admin verify).
    const deadline = p.pay_expires_at
      ? Math.max(new Date(p.pay_expires_at).getTime() + 30 * 60_000, new Date(p.created_at).getTime() + pendingTtlMs)
      : new Date(p.created_at).getTime() + pendingTtlMs;
    if (outcome === 'still_pending' && now().getTime() > deadline) {
      const r = await query(
        `UPDATE payments SET status = 'expired', failure_reason = 'no confirmation from provider', updated_at = $2
         WHERE id = $1 AND status = 'pending' RETURNING id`, [p.id, now()]);
      if (r.length) {
        outcome = 'expired';
        await audit(undefined, 'system', 'system', 'payment_expired', p.user_id, { payment_id: p.id });
      }
    }
    counts[outcome] = (counts[outcome] ?? 0) + 1;
  }
  return counts;
}

/** Background job: move lapsed memberships to expired (entitlement checks dates directly anyway). */
export async function expireDue(): Promise<number> {
  const due = await query<{ id: string; user_id: string }>(
    `SELECT id, user_id FROM subscriptions WHERE status = 'active' AND expires_at <= $1`, [now()]);
  let n = 0;
  for (const s of due) {
    await tx(async (c) => {
      await query('SELECT id FROM subscriptions WHERE id = $1 FOR UPDATE', [s.id], c);
      const after = await recompute(c, s.id);
      if (after.status === 'expired') {
        n++;
        await audit(c, 'system', 'system', 'subscription_expired', s.user_id, { expires_at: after.expires_at });
      }
    });
  }
  return n;
}

/** Background job: queue expiry notices once per period end (7 days, 1 day, expired). */
export async function queueExpiryNotices(): Promise<number> {
  const t = now();
  const rows = await query<{ id: string }>(
    `INSERT INTO notices (user_id, kind, subscription_id, period_end)
     SELECT s.user_id, k.kind, s.id, s.expires_at FROM subscriptions s
     JOIN (VALUES ('expires_7d', interval '7 days'), ('expires_1d', interval '1 day'), ('expired', interval '0')) AS k(kind, lead)
       ON (k.kind = 'expired' AND s.status = 'expired' AND s.expires_at <= $1)
       OR (k.kind <> 'expired' AND s.status = 'active' AND s.expires_at <= $1::timestamptz + k.lead AND s.expires_at > $1::timestamptz)
     ON CONFLICT (subscription_id, kind, period_end) DO NOTHING RETURNING id`,
    [t]);
  return rows.length;
}

/* ------------------------------------------------------------------ entitlement */

export interface Entitlement {
  eligible: boolean;
  status: SubStatus | 'none';
  expiresAt: string | null;
  reasons: string[];
}

function exemptEmails(): string[] {
  return (process.env.SUBSCRIPTION_EXEMPT_EMAILS ?? '').split(',').map((s) => s.trim().toLowerCase()).filter(Boolean);
}

export async function entitlement(userId: string, email = ''): Promise<Entitlement> {
  if (email && exemptEmails().includes(email.toLowerCase())) {
    return { eligible: true, status: 'active', expiresAt: null, reasons: ['exempt'] };
  }
  const t = now();
  const rows = await query<Subscription & { covered: boolean }>(
    `SELECT s.*, EXISTS (SELECT 1 FROM subscription_periods p WHERE p.subscription_id = s.id AND p.reversed_at IS NULL
                          AND p.starts_at <= $2 AND p.ends_at > $2) AS covered
     FROM subscriptions s WHERE s.user_id = $1`, [userId, t]);
  const s = rows[0];
  if (!s) return { eligible: false, status: 'none', expiresAt: null, reasons: ['no_subscription'] };
  const reasons: string[] = [];
  if (s.cancelled_at) reasons.push('cancelled');
  if (s.suspended_at) reasons.push('suspended');
  if (!s.covered) reasons.push(s.expires_at ? 'expired' : 'payment_pending');
  const status: SubStatus = s.cancelled_at ? 'cancelled' : s.suspended_at ? 'suspended'
    : s.covered ? 'active' : s.expires_at ? 'expired' : 'pending';
  return {
    eligible: reasons.length === 0,
    status,
    expiresAt: s.expires_at ? new Date(s.expires_at).toISOString() : null,
    reasons,
  };
}

/* ------------------------------------------------------------------ user reads */

export async function mySubscription(userId: string) {
  const sub = (await query<Subscription>('SELECT * FROM subscriptions WHERE user_id = $1', [userId]))[0] ?? null;
  const periods = sub
    ? await query(`SELECT kind, plan_id, starts_at, ends_at, amount::text, currency, reversed_at FROM subscription_periods
                   WHERE subscription_id = $1 ORDER BY starts_at`, [sub.id])
    : [];
  const payments = await query(
    `SELECT id, plan_id, amount::text, currency, network, msisdn_masked, reference, status, failure_reason, created_at, succeeded_at,
            pay_to, pay_expires_at, tx_hash, amount_received::text, confirmations
     FROM payments WHERE user_id = $1 ORDER BY created_at DESC LIMIT 50`, [userId]);
  return { subscription: sub, periods, payments };
}

export async function myPayment(userId: string, paymentId: string) {
  if (!/^[0-9a-f-]{36}$/i.test(paymentId)) return null;
  const rows = await query(
    `SELECT id, plan_id, amount::text, currency, network, msisdn_masked, reference, status, failure_reason, created_at, succeeded_at,
            pay_to, pay_expires_at, tx_hash, amount_received::text, confirmations
     FROM payments WHERE id = $1 AND user_id = $2`, [paymentId, userId]);
  return rows[0] ?? null;
}

/* ------------------------------------------------------------------ admin */

async function adminSubscription(c: pg.PoolClient, userId: string): Promise<Subscription> {
  const rows = await query<Subscription>('SELECT * FROM subscriptions WHERE user_id = $1 FOR UPDATE', [userId], c);
  if (!rows[0]) throw new BillingError('no_subscription', 404);
  return rows[0];
}

export async function adminExtend(adminId: string, userId: string, days: number, reason: string): Promise<Subscription> {
  if (!Number.isInteger(days) || days < 1 || days > 366) throw new BillingError('bad_days', 400);
  if (!reason?.trim()) throw new BillingError('reason_required', 400);
  return tx(async (c) => {
    const monthly = (await query<Plan>(`SELECT id, price_amount::text, currency FROM plans ORDER BY sort_order LIMIT 1`, [], c))[0];
    const sub = await lockSubscription(c, userId, monthly.id, '0', monthly.currency);
    const t = now();
    const last = (await query<{ last_end: Date | null }>(
      `SELECT max(ends_at) AS last_end FROM subscription_periods WHERE subscription_id = $1 AND reversed_at IS NULL`, [sub.id], c))[0];
    const lastEnd = last?.last_end ? new Date(last.last_end) : null;
    const start = lastEnd && lastEnd > t ? lastEnd : t;
    await query(
      `INSERT INTO subscription_periods (subscription_id, kind, starts_at, ends_at, reason, created_by)
       VALUES ($1, 'admin_extension', $2::timestamptz, $2::timestamptz + make_interval(days => $3::int), $4, $5)`,
      [sub.id, start, days, reason.trim(), adminId], c);
    const before = sub.expires_at;
    const after = await recompute(c, sub.id);
    await audit(c, adminId, 'admin', 'subscription_extended', userId, { days, reason, expires_before: before, expires_after: after.expires_at });
    return after;
  });
}

export async function adminSuspend(adminId: string, userId: string, reason: string): Promise<Subscription> {
  if (!reason?.trim()) throw new BillingError('reason_required', 400);
  return tx(async (c) => {
    const sub = await adminSubscription(c, userId);
    await query('UPDATE subscriptions SET suspended_at = $2, suspended_reason = $3 WHERE id = $1', [sub.id, now(), reason.trim()], c);
    const after = await recompute(c, sub.id);
    await audit(c, adminId, 'admin', 'subscription_suspended', userId, { reason });
    return after;
  });
}

export async function adminReactivate(adminId: string, userId: string, reason: string): Promise<Subscription> {
  return tx(async (c) => {
    const sub = await adminSubscription(c, userId);
    await query('UPDATE subscriptions SET suspended_at = NULL, suspended_reason = NULL, cancelled_at = NULL WHERE id = $1', [sub.id], c);
    const after = await recompute(c, sub.id);
    await audit(c, adminId, 'admin', 'subscription_reactivated', userId, { reason: reason ?? '' , status_after: after.status });
    return after;
  });
}

export async function adminCancel(adminId: string, userId: string, reason: string): Promise<Subscription> {
  if (!reason?.trim()) throw new BillingError('reason_required', 400);
  return tx(async (c) => {
    const sub = await adminSubscription(c, userId);
    await query('UPDATE subscriptions SET cancelled_at = $2 WHERE id = $1', [sub.id, now()], c);
    const after = await recompute(c, sub.id);
    await audit(c, adminId, 'admin', 'subscription_cancelled', userId, { reason });
    return after;
  });
}

/** Admin "verify": re-ask the provider. Never marks a payment paid by hand. */
export async function adminVerifyPayment(adminId: string, paymentId: string): Promise<SettleOutcome> {
  const p = (await query<Payment>('SELECT * FROM payments WHERE id = $1', [paymentId]))[0];
  if (!p) throw new BillingError('unknown_payment', 404);
  const outcome = await settleByReference(p.reference, adminId);
  await audit(undefined, adminId, 'admin', 'payment_verify_requested', p.user_id, { payment_id: p.id, outcome });
  return outcome;
}

/** Record a refund the operator made through the provider's dashboard. */
export async function adminRecordRefund(adminId: string, paymentId: string, reason: string, providerRef: string | null) {
  if (!reason?.trim()) throw new BillingError('reason_required', 400);
  return tx(async (c) => {
    const p = (await query<Payment>('SELECT * FROM payments WHERE id = $1 FOR UPDATE', [paymentId], c))[0];
    if (!p) throw new BillingError('unknown_payment', 404);
    if (p.status !== 'succeeded') throw new BillingError('payment_not_refundable', 409);
    await reversePayment(c, p, 'refund', reason.trim(), adminId, 'admin', providerRef);
    return { ok: true };
  });
}

export async function adminListSubscribers(status?: string) {
  const ok = ['pending', 'active', 'expired', 'suspended', 'cancelled'];
  return query(
    `SELECT user_id, plan_id, status, starts_at, expires_at, suspended_reason, payment_reference, updated_at
     FROM subscriptions ${status && ok.includes(status) ? 'WHERE status = $1' : ''} ORDER BY updated_at DESC LIMIT 500`,
    status && ok.includes(status) ? [status] : []);
}

export async function adminListPayments(status?: string) {
  const ok = ['pending', 'succeeded', 'failed', 'reversed', 'expired'];
  return query(
    `SELECT id, user_id, plan_id, amount::text, currency, provider, network, msisdn_masked, reference, provider_tx_id,
            status, failure_reason, created_at, succeeded_at, pay_to, pay_expires_at, tx_hash, amount_received::text, confirmations
     FROM payments ${status && ok.includes(status) ? 'WHERE status = $1' : ''} ORDER BY created_at DESC LIMIT 500`,
    status && ok.includes(status) ? [status] : []);
}

export async function adminRevenue(from: Date, to: Date) {
  return query(
    `WITH paid AS (
       SELECT date_trunc('month', succeeded_at AT TIME ZONE 'Africa/Kampala') AS month, plan_id, currency,
              count(*) AS payments, sum(amount) AS gross
       FROM payments WHERE status IN ('succeeded', 'reversed') AND succeeded_at >= $1 AND succeeded_at < $2
       GROUP BY 1, 2, 3),
     back AS (
       SELECT date_trunc('month', r.created_at AT TIME ZONE 'Africa/Kampala') AS month, p.plan_id, r.currency,
              sum(r.amount) AS refunded
       FROM refunds r JOIN payments p ON p.id = r.payment_id WHERE r.created_at >= $1 AND r.created_at < $2
       GROUP BY 1, 2, 3)
     SELECT to_char(coalesce(paid.month, back.month), 'YYYY-MM') AS month, coalesce(paid.plan_id, back.plan_id) AS plan_id,
            coalesce(paid.currency, back.currency) AS currency, currency_decimals(coalesce(paid.currency, back.currency)) AS decimals, coalesce(paid.payments, 0)::int AS payments,
            coalesce(paid.gross, 0)::text AS gross, coalesce(back.refunded, 0)::text AS refunded,
            (coalesce(paid.gross, 0) - coalesce(back.refunded, 0))::text AS net
     FROM paid FULL JOIN back ON paid.month = back.month AND paid.plan_id = back.plan_id AND paid.currency = back.currency
     ORDER BY 1, 2`,
    [from, to]);
}

export async function adminExpiring(days: number) {
  return query(
    `SELECT user_id, plan_id, expires_at FROM subscriptions
     WHERE status = 'active' AND expires_at <= $1 ORDER BY expires_at`,
    [new Date(now().getTime() + Math.max(1, Math.min(days, 90)) * 86_400_000)]);
}

export async function adminAudit(limit = 200, userId?: string) {
  return query(
    `SELECT id, ts, actor, actor_role, action, target_user_id, detail FROM audit_log
     ${userId ? 'WHERE target_user_id = $2' : ''} ORDER BY id DESC LIMIT $1`,
    userId ? [Math.min(limit, 1000), userId] : [Math.min(limit, 1000)]);
}
