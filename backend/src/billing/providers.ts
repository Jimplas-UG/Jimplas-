/**
 * Payment providers. The service never trusts a callback body for money: a callback only says
 * "look at reference X"; the payment is settled from provider.getStatus(X), checked against the
 * amount, currency and reference we stored when we initiated it.
 *
 * Only the sandbox provider exists until the owner picks real ones: mobile money (MTN MoMo / Airtel
 * Money via an aggregator) and USDT (Binance Pay merchant API, a crypto processor, or an own chain
 * watcher). A real provider implements the same interface. Live providers are refused unless
 * PAYMENTS_LIVE_ENABLED=1 (owner decision 2026-12-04: no real payments yet).
 *
 * Mobile money and USDT can use different providers: PAYMENTS_PROVIDER and USDT_PAYMENTS_PROVIDER.
 */
import { createHmac, randomUUID, timingSafeEqual } from 'node:crypto';

export type MobileNetwork = 'mtn' | 'airtel';
export type CryptoNetwork = 'usdt_trc20' | 'usdt_bep20' | 'binance_pay';
export type Network = MobileNetwork | CryptoNetwork;
export const MOBILE_NETWORKS: readonly MobileNetwork[] = ['mtn', 'airtel'];
export const CRYPTO_NETWORKS: readonly CryptoNetwork[] = ['usdt_trc20', 'usdt_bep20', 'binance_pay'];
export function isCryptoNetwork(n: string): n is CryptoNetwork {
  return (CRYPTO_NETWORKS as readonly string[]).includes(n);
}
export function isMobileNetwork(n: string): n is MobileNetwork {
  return (MOBILE_NETWORKS as readonly string[]).includes(n);
}
export type ProviderPaymentStatus = 'pending' | 'succeeded' | 'failed' | 'reversed';

export interface InitiateRequest {
  reference: string;
  amount: number; // minor units: whole UGX, micro-USDT
  currency: string;
  msisdn: string | null; // mobile money only
  network: Network;
  description: string;
}

export interface InitiateResult {
  status: 'pending' | 'failed';
  providerTxId?: string;
  failureReason?: string;
  /** USDT: where and until when the user must send exactly `amount`. */
  payTo?: string;
  payExpiresAt?: Date;
}

export interface ProviderStatus {
  reference: string;
  providerTxId: string | null;
  status: ProviderPaymentStatus;
  amount: number; // what actually arrived, minor units
  currency: string;
  failureReason?: string;
  /** USDT: transaction hash (or Binance Pay transaction id) and confirmations the provider counted. */
  txHash?: string | null;
  confirmations?: number;
}

export interface CallbackNotice {
  eventId: string;
  reference: string;
}

export interface PaymentProvider {
  readonly name: string;
  readonly live: boolean;
  supports(network: Network): boolean;
  initiate(req: InitiateRequest): Promise<InitiateResult>;
  /** Verify the signature over the raw body. Returns null when it does not verify. */
  verifyCallback(rawBody: Buffer, headers: Record<string, string | string[] | undefined>): CallbackNotice | null;
  getStatus(reference: string): Promise<ProviderStatus>;
}

/* ------------------------------------------------------------------ sandbox */

interface SandboxTx {
  reference: string;
  providerTxId: string;
  amount: number;
  currency: string;
  status: ProviderPaymentStatus;
  failureReason?: string;
  network: Network;
  txHash?: string | null;
  confirmations?: number;
}

/**
 * In-process simulator. Behaves like an aggregator: initiate returns pending, the "customer" approves
 * or declines later (complete()), and the provider posts an HMAC-signed callback.
 */
export class SandboxProvider implements PaymentProvider {
  readonly name = 'sandbox';
  readonly live = false;
  private txs = new Map<string, SandboxTx>();

  constructor(private readonly secret: string) {
    if (secret.length < 16) throw new Error('SANDBOX_WEBHOOK_SECRET must be at least 16 chars');
  }

  supports(_network: Network): boolean {
    return true;
  }

  async initiate(req: InitiateRequest): Promise<InitiateResult> {
    // MSISDNs ending in 0000 simulate a provider-side rejection at initiation.
    if (req.msisdn?.endsWith('0000')) return { status: 'failed', failureReason: 'sandbox: number not registered for mobile money' };
    const providerTxId = `sbx_${randomUUID()}`;
    this.txs.set(req.reference, {
      reference: req.reference,
      providerTxId,
      amount: req.amount,
      currency: req.currency,
      status: 'pending',
      network: req.network,
    });
    if (!isCryptoNetwork(req.network)) return { status: 'pending', providerTxId };
    // A real processor returns a per-payment deposit address (or a Binance Pay checkout link).
    const tag = randomUUID().replace(/-/g, '');
    const payTo = req.network === 'usdt_trc20' ? `TSandbox${tag.slice(0, 26)}`
      : req.network === 'usdt_bep20' ? `0x5a4d${tag}`.slice(0, 42)
        : `https://sandbox.binancepay.invalid/checkout/${tag}`;
    return { status: 'pending', providerTxId, payTo, payExpiresAt: new Date(Date.now() + 60 * 60_000) };
  }

  async getStatus(reference: string): Promise<ProviderStatus> {
    const t = this.txs.get(reference);
    if (!t) throw new Error(`sandbox: unknown reference ${reference}`);
    return { ...t, providerTxId: t.providerTxId };
  }

  /** Simulate the customer's outcome. Returns the signed callback the provider would POST. */
  complete(
    reference: string,
    outcome: ProviderPaymentStatus,
    opts: { amount?: number; failureReason?: string; txHash?: string; confirmations?: number } = {},
  ): { body: Buffer; headers: Record<string, string> } {
    const t = this.txs.get(reference);
    if (!t) throw new Error(`sandbox: unknown reference ${reference}`);
    t.status = outcome;
    if (opts.amount !== undefined) t.amount = opts.amount; // e.g. customer paid a different amount
    if (opts.failureReason) t.failureReason = opts.failureReason;
    if (isCryptoNetwork(t.network) && outcome === 'succeeded') {
      t.txHash = opts.txHash ?? `0x${randomUUID().replace(/-/g, '')}${randomUUID().replace(/-/g, '')}`;
      t.confirmations = opts.confirmations ?? 20;
    }
    return this.signedCallback({ event_id: `evt_${randomUUID()}`, reference, status: outcome });
  }

  signedCallback(payload: Record<string, unknown>): { body: Buffer; headers: Record<string, string> } {
    const body = Buffer.from(JSON.stringify(payload));
    return { body, headers: { 'x-sandbox-signature': this.sign(body) } };
  }

  private sign(body: Buffer): string {
    return createHmac('sha256', this.secret).update(body).digest('hex');
  }

  verifyCallback(rawBody: Buffer, headers: Record<string, string | string[] | undefined>): CallbackNotice | null {
    const sent = String(headers['x-sandbox-signature'] ?? '');
    const want = this.sign(rawBody);
    if (sent.length !== want.length || !timingSafeEqual(Buffer.from(sent), Buffer.from(want))) return null;
    try {
      const p = JSON.parse(rawBody.toString('utf8')) as { event_id?: unknown; reference?: unknown };
      if (typeof p.event_id !== 'string' || typeof p.reference !== 'string') return null;
      return { eventId: p.event_id, reference: p.reference };
    } catch {
      return null;
    }
  }
}

/* ------------------------------------------------------------------ registry */

const providers = new Map<string, PaymentProvider>();

export function registerProvider(p: PaymentProvider): void {
  if (p.live && process.env.PAYMENTS_LIVE_ENABLED !== '1') {
    throw new Error(`live payment provider ${p.name} refused: PAYMENTS_LIVE_ENABLED is not 1`);
  }
  providers.set(p.name, p);
}

export function getProvider(name: string): PaymentProvider | null {
  return providers.get(name) ?? null;
}

export function activeProviderName(): string {
  return (process.env.PAYMENTS_PROVIDER ?? 'sandbox').trim() || 'sandbox';
}

export function usdtProviderName(): string {
  return (process.env.USDT_PAYMENTS_PROVIDER ?? 'sandbox').trim() || 'sandbox';
}

/** Provider that handles a payment method, or null when none is configured for it. */
export function providerForNetwork(network: Network): PaymentProvider | null {
  const p = getProvider(isCryptoNetwork(network) ? usdtProviderName() : activeProviderName());
  return p && p.supports(network) ? p : null;
}

/** USDT methods the user may pick (USDT_NETWORKS, default all). */
export function enabledCryptoNetworks(): CryptoNetwork[] {
  const raw = (process.env.USDT_NETWORKS ?? CRYPTO_NETWORKS.join(',')).split(',').map((s) => s.trim());
  return CRYPTO_NETWORKS.filter((n) => raw.includes(n));
}

/** Boot-time setup from env. */
export function initProvidersFromEnv(): void {
  for (const name of new Set([activeProviderName(), usdtProviderName()])) {
    if (name === 'sandbox') {
      const secret = (process.env.SANDBOX_WEBHOOK_SECRET ?? '').trim();
      if (secret) registerProvider(new SandboxProvider(secret));
      continue;
    }
    throw new Error(`payment provider ${name} is not implemented yet`);
  }
}

export function resetProvidersForTests(): void {
  providers.clear();
}
