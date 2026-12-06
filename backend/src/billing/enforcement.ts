/**
 * Subscription enforcement — an access layer in front of the bridge. It never changes signals, exits or
 * sizing. Owner decision 2026-12-04: an expired/suspended subscription blocks NEW entries only; the bot
 * keeps managing exits of open positions and the user can always view and close them.
 *
 *   SUBSCRIPTIONS_ENFORCED=1     turn enforcement on (default off while payments are sandbox-only)
 *   SUBSCRIPTION_EXEMPT_EMAILS   comma list treated as entitled (e.g. the operator)
 */
import { findUserById, findUserByEmail } from '../auth/store';
import { billingConfigured } from './db';
import { entitlement, type Entitlement } from './service';
import { audit } from './db';

export function subscriptionsEnforced(): boolean {
  return process.env.SUBSCRIPTIONS_ENFORCED === '1';
}

/** Bridge routes that start or widen exposure, or change trading setup. Everything else stays open. */
export function isEntryRoute(method: string, bridgePath: string, body: Buffer | undefined): boolean {
  if (method !== 'POST') return false;
  const p = bridgePath.replace(/\/+$/, '');
  if (p === '/api/order' || p === '/api/scanner/risk' || p === '/api/login' || p === '/api/attach') return true;
  if (p === '/api/scanner/exec') {
    // Halting is always allowed; only arming (enabled true or no body) is an entry.
    try {
      const parsed = body?.length ? JSON.parse(body.toString('utf8')) : {};
      return parsed?.enabled !== false;
    } catch {
      return true;
    }
  }
  return false;
}

export interface GateResult {
  ok: boolean;
  http?: number;
  reason?: string;
  entitlement?: Entitlement;
}

export async function checkEntryAllowed(userId: string | undefined): Promise<GateResult> {
  if (!subscriptionsEnforced()) return { ok: true };
  if (!userId) return { ok: false, http: 401, reason: 'login_required_for_trading' };
  if (!billingConfigured()) return { ok: false, http: 503, reason: 'billing_unavailable' };
  const user = findUserById(userId);
  if (!user) return { ok: false, http: 401, reason: 'unknown_user' };
  try {
    const ent = await entitlement(user.id, user.email);
    if (!ent.eligible) return { ok: false, http: 402, reason: `subscription_${ent.reasons[0] ?? 'inactive'}`, entitlement: ent };
    return { ok: true, entitlement: ent };
  } catch {
    return { ok: false, http: 503, reason: 'billing_unavailable' }; // fail closed for entries
  }
}

/* ------------------------------------------------------------------ automated entries */

type Fetch = typeof fetch;

/**
 * The single-account bridge trades the owner's Binance account. When the owner's subscription is not
 * eligible, halt automated entries through the bridge's existing /api/scanner/exec {enabled:false}
 * (blocks new entries, exits keep running). Never re-arms by itself: the user starts trading again.
 * Phase 3 workers will call checkEntryAllowed() per account instead.
 */
export class EntitlementWatcher {
  private lastEligible: boolean | null = null;
  private timer: ReturnType<typeof setInterval> | null = null;

  constructor(
    private readonly bridgeUrl: string,
    private readonly bridgeToken: string,
    private readonly fetchImpl: Fetch = fetch,
  ) {}

  ownerUserId(): string | null {
    const ids = (process.env.BINANCE_OWNER_USER_IDS ?? '').split(',').map((s) => s.trim()).filter(Boolean);
    if (ids[0]) return ids[0];
    const email = (process.env.BINANCE_OWNER_EMAILS ?? '').split(',').map((s) => s.trim()).filter(Boolean)[0];
    return email ? findUserByEmail(email)?.id ?? null : null;
  }

  async tick(): Promise<'disabled' | 'eligible' | 'halted' | 'no_owner'> {
    if (!subscriptionsEnforced()) return 'disabled';
    const owner = this.ownerUserId();
    if (!owner) return 'no_owner';
    const gate = await checkEntryAllowed(owner);
    if (gate.ok) {
      if (this.lastEligible === false) {
        await audit(undefined, 'system', 'system', 'entitlement_restored', owner, { note: 'trading not re-armed automatically' }).catch(() => {});
      }
      this.lastEligible = true;
      return 'eligible';
    }
    const res = await this.fetchImpl(`${this.bridgeUrl.replace(/\/$/, '')}/api/scanner/exec`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...(this.bridgeToken ? { 'X-Bridge-Token': this.bridgeToken } : {}) },
      body: JSON.stringify({ enabled: false }),
      signal: AbortSignal.timeout(10_000),
    }).catch(() => null);
    if (this.lastEligible !== false) {
      await audit(undefined, 'system', 'system', 'automated_entries_halted', owner, {
        reason: gate.reason, bridge_http: res?.status ?? null, exits: 'still managed',
      }).catch(() => {});
    }
    this.lastEligible = false;
    return 'halted';
  }

  start(intervalMs = 60_000): void {
    if (this.timer) return;
    const run = () => void this.tick().catch((e) => console.error('[billing] watcher', e instanceof Error ? e.message : e));
    run();
    this.timer = setInterval(run, intervalMs);
    this.timer.unref?.();
  }

  stop(): void {
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
  }
}
