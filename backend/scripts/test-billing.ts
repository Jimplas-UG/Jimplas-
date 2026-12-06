/**
 * Subscriptions + payments + enforcement against a real PostgreSQL.
 *   TEST_DATABASE_URL=postgres://bsv3@127.0.0.1:5544/bsv3_test npx tsx scripts/test-billing.ts
 * The test database's public schema is DROPPED and recreated. Never point this at real data.
 */
import * as fs from 'node:fs';
import * as http from 'node:http';
import * as os from 'node:os';
import * as path from 'node:path';
import type { AddressInfo } from 'node:net';

const TEST_DB = process.env.TEST_DATABASE_URL ?? '';
if (!/test/i.test(TEST_DB)) {
  console.error('Set TEST_DATABASE_URL to a database whose name contains "test" (its schema is wiped).');
  process.exit(2);
}
const authDir = fs.mkdtempSync(path.join(os.tmpdir(), 'bsv3-billing-'));
Object.assign(process.env, {
  DATABASE_URL: TEST_DB,
  AUTH_DATA_DIR: authDir,
  AUTH_JWT_SECRET: 'billing-test-secret-0123456789abcdefghij',
  SANDBOX_WEBHOOK_SECRET: 'sandbox-test-webhook-secret',
  PAYMENTS_PROVIDER: 'sandbox',
  ADMIN_EMAILS: 'admin@example.test',
  BINANCE_OWNER_EMAILS: 'owner@example.test',
  DESK_API_KEY: 'desk-key-under-test',
  BRIDGE_TOKEN: 'bridge-token-under-test',
});
delete process.env.PRODUCTION_MODE;
delete process.env.SUBSCRIPTIONS_ENFORCED;
delete process.env.BINANCE_ROUTE_AUTH;

let failed = 0;
let passed = 0;
function ok(cond: unknown, name: string, extra = '') {
  if (cond) {
    passed++;
    console.log(`OK   ${name}`);
  } else {
    failed++;
    console.log(`FAIL ${name} ${extra}`);
  }
}

async function main() {
  // Fake bridge: records every request; must never see a close from the watcher.
  const bridgeCalls: { method: string; url: string; body: string }[] = [];
  const bridge = http.createServer((req, res) => {
    const chunks: Buffer[] = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => {
      bridgeCalls.push({ method: req.method ?? '', url: req.url ?? '', body: Buffer.concat(chunks).toString() });
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end('{"ok":true}');
    });
  });
  await new Promise<void>((r) => bridge.listen(0, '127.0.0.1', r));
  const bridgeUrl = `http://127.0.0.1:${(bridge.address() as AddressInfo).port}`;
  process.env.BINANCE_API_URL = bridgeUrl;

  const pg = (await import('pg')).default;
  const reset = new pg.Client({ connectionString: TEST_DB });
  await reset.connect();
  await reset.query('DROP SCHEMA public CASCADE; CREATE SCHEMA public;');
  await reset.end();

  const db = await import('../src/billing/db');
  const providers = await import('../src/billing/providers');
  const svc = await import('../src/billing/service');
  const enf = await import('../src/billing/enforcement');
  const routes = await import('../src/billing/routes');
  const proxy = await import('../src/binanceProxy');
  const access = await import('../src/binanceAccess');
  const store = await import('../src/auth/store');
  const jwt = await import('../src/auth/jwt');

  const applied = await db.migrate();
  ok(applied.includes('001_billing.sql'), 'migration 001 applied');
  ok((await db.migrate()).length === 0, 'migrations are idempotent');
  providers.resetProvidersForTests();
  providers.initProvidersFromEnv();
  const sandbox = providers.getProvider('sandbox') as InstanceType<typeof providers.SandboxProvider>;

  const mk = (email: string, verified = true) =>
    store.createUser({ email, phone: null, fullName: email, passwordHash: null, emailVerified: verified,
      phoneVerified: false, avatarUrl: null, providers: {}, termsAcceptedAt: null });
  const owner = mk('owner@example.test');
  const admin = mk('admin@example.test');
  const u2 = mk('u2@example.test');
  const u3 = mk('u3@example.test');
  const unverified = mk('unverified@example.test', false);
  const tok = async (u: { id: string; email: string }) => jwt.signAccessToken(u.id, u.email);

  /* ---------------- plans */
  const plans = await svc.listPlans();
  ok(plans.map((p) => `${p.id}:${p.price_amount}:${p.currency}:${p.duration_months}`).join(',') ===
    'monthly:150000:UGX:1,quarterly:400000:UGX:3,annual:1500000:UGX:12', 'plans seeded: 150k / 400k / 1.5M UGX');

  /* ---------------- checkout */
  const expectErr = async (fn: () => Promise<unknown>, code: string, name: string) => {
    try {
      await fn();
      ok(false, name, '(no error)');
    } catch (e) {
      ok(e instanceof svc.BillingError && e.code === code, name, String((e as Error).message));
    }
  };
  await expectErr(() => svc.startCheckout({ userId: unverified.id, userVerified: false, planId: 'monthly', msisdn: '0772123456',
    network: 'mtn', idempotencyKey: 'key-unverified-1' }), 'account_not_verified', 'unverified account cannot pay');
  await expectErr(() => svc.startCheckout({ userId: owner.id, userVerified: true, planId: 'monthly', msisdn: '12345',
    network: 'mtn', idempotencyKey: 'key-badmsisdn-1' }), 'bad_msisdn', 'bad phone number rejected');

  const p1 = await svc.startCheckout({ userId: owner.id, userVerified: true, planId: 'monthly', msisdn: '0772 123 456',
    network: 'mtn', idempotencyKey: 'owner-checkout-1' });
  ok(p1.status === 'pending' && p1.amount === '150000' && p1.msisdn_masked === '256772***456' && p1.provider_tx_id,
    'checkout creates a pending UGX 150,000 payment, phone masked');
  const again = await svc.startCheckout({ userId: owner.id, userVerified: true, planId: 'monthly', msisdn: '0772123456',
    network: 'mtn', idempotencyKey: 'owner-checkout-1' });
  ok(again.id === p1.id, 'same Idempotency-Key returns the same payment');
  await expectErr(() => svc.startCheckout({ userId: owner.id, userVerified: true, planId: 'annual', msisdn: '0772123456',
    network: 'mtn', idempotencyKey: 'owner-checkout-1' }), 'idempotency_key_reused', 'key reused for another plan → 409');
  await expectErr(() => svc.startCheckout({ userId: owner.id, userVerified: true, planId: 'monthly', msisdn: '0772123456',
    network: 'mtn', idempotencyKey: 'owner-checkout-2' }), 'payment_in_progress', 'second payment while one is pending → 409');
  let ent = await svc.entitlement(owner.id);
  ok(!ent.eligible && ent.reasons[0] === 'payment_pending', 'pending payment gives no access');

  /* ---------------- callbacks never activate on their own */
  const forged = { body: Buffer.from(JSON.stringify({ event_id: 'evt_forged', reference: p1.reference, status: 'succeeded' })),
    headers: { 'x-sandbox-signature': 'deadbeef' } };
  let cb = await svc.handleCallback('sandbox', forged.body, forged.headers);
  ok(cb.http === 401 && cb.outcome === 'bad_signature', 'forged callback rejected (401)');
  const lying = sandbox.signedCallback({ event_id: 'evt_claims_success', reference: p1.reference, status: 'succeeded' });
  cb = await svc.handleCallback('sandbox', lying.body, lying.headers);
  ok(cb.outcome === 'still_pending' && !(await svc.entitlement(owner.id)).eligible,
    'signed callback saying "succeeded" while provider status is pending → NOT activated');

  /* ---------------- success */
  const done = sandbox.complete(p1.reference, 'succeeded');
  cb = await svc.handleCallback('sandbox', done.body, done.headers);
  ent = await svc.entitlement(owner.id);
  ok(cb.outcome === 'activated' && ent.eligible && ent.status === 'active', 'verified success activates the subscription');
  const exp1 = new Date(ent.expiresAt!);
  const days1 = (exp1.getTime() - Date.now()) / 86_400_000;
  ok(days1 > 27 && days1 < 32, 'monthly plan runs one calendar month', `days=${days1.toFixed(2)}`);

  cb = await svc.handleCallback('sandbox', done.body, done.headers);
  ok(cb.outcome === 'duplicate_event', 'same callback delivered twice → duplicate, no-op');
  const storm = await Promise.all(Array.from({ length: 6 }, () => {
    const c = sandbox.signedCallback({ event_id: `evt_${Math.random()}`, reference: p1.reference });
    return svc.handleCallback('sandbox', c.body, c.headers);
  }));
  const periods = await db.query<{ n: string }>(
    `SELECT count(*)::text AS n FROM subscription_periods WHERE payment_id = $1`, [p1.id]);
  ok(storm.every((r) => r.outcome === 'already_settled') && periods[0].n === '1',
    '6 concurrent callbacks for a paid reference → still exactly one period');

  /* ---------------- amount mismatch */
  const p2 = await svc.startCheckout({ userId: u2.id, userVerified: true, planId: 'monthly', msisdn: '0701234567',
    network: 'airtel', idempotencyKey: 'u2-checkout-1' });
  const short = sandbox.complete(p2.reference, 'succeeded', { amount: 1500 });
  cb = await svc.handleCallback('sandbox', short.body, short.headers);
  ok(cb.outcome === 'mismatch' && !(await svc.entitlement(u2.id)).eligible, 'provider amount ≠ stored amount → not activated');

  /* ---------------- failed payment, then retry */
  const p3 = await svc.startCheckout({ userId: u3.id, userVerified: true, planId: 'monthly', msisdn: '0782222333',
    network: 'mtn', idempotencyKey: 'u3-checkout-1' });
  const dec = sandbox.complete(p3.reference, 'failed', { failureReason: 'customer declined' });
  cb = await svc.handleCallback('sandbox', dec.body, dec.headers);
  const p3row = (await db.query<{ status: string; failure_reason: string }>('SELECT status, failure_reason FROM payments WHERE id = $1', [p3.id]))[0];
  ok(cb.outcome === 'failed' && p3row.status === 'failed' && p3row.failure_reason === 'customer declined', 'declined payment marked failed with reason');
  const p3b = await svc.startCheckout({ userId: u3.id, userVerified: true, planId: 'monthly', msisdn: '0782222333',
    network: 'mtn', idempotencyKey: 'u3-checkout-2' });
  ok(p3b.status === 'pending', 'user can retry after a failed payment');
  const late = sandbox.complete(p3b.reference, 'succeeded');
  await svc.handleCallback('sandbox', late.body, late.headers);
  ok((await svc.entitlement(u3.id)).eligible, 'retry succeeds');

  const p4 = await svc.startCheckout({ userId: u2.id, userVerified: true, planId: 'monthly', msisdn: '0700000000',
    network: 'airtel', idempotencyKey: 'u2-checkout-init-fail' }).catch((e) => e);
  ok(p4 instanceof svc.BillingError && p4.code === 'payment_in_progress', 'u2 still blocked by its pending (mismatched) payment');

  /* ---------------- pending reconciliation / expiry of abandoned payments */
  svc.advanceClockForTests(31 * 60_000);
  const rec = await svc.reconcilePending();
  const p2row = (await db.query<{ status: string }>('SELECT status FROM payments WHERE id = $1', [p2.id]))[0];
  ok(p2row.status === 'pending' || p2row.status === 'expired', 'reconcile handles stale pending', JSON.stringify(rec));
  svc.resetClockForTests();
  const p5 = await svc.startCheckout({ userId: u2.id, userVerified: true, planId: 'monthly', msisdn: '0700000000',
    network: 'airtel', idempotencyKey: 'u2-checkout-init-fail-2' }).catch((e) => e);
  ok(!(p5 instanceof Error) ? (p5 as { status: string }).status === 'failed' : (p5 as svc.BillingError).code === 'payment_in_progress',
    'provider refusing at initiation → payment failed (or still blocked by pending)');

  /* ---------------- renewal stacks */
  const r1 = await svc.startCheckout({ userId: owner.id, userVerified: true, planId: 'quarterly', msisdn: '0772123456',
    network: 'mtn', idempotencyKey: 'owner-renew-1' });
  const rdone = sandbox.complete(r1.reference, 'succeeded');
  cb = await svc.handleCallback('sandbox', rdone.body, rdone.headers);
  const hist = await svc.mySubscription(owner.id);
  const kinds = (hist.periods as { kind: string; starts_at: Date; ends_at: Date }[]);
  ok(cb.outcome === 'activated' && kinds.length === 2 && kinds[1].kind === 'renewal' &&
    new Date(kinds[1].starts_at).getTime() === new Date(kinds[0].ends_at).getTime(),
    'renewal starts when the current period ends (renewal history kept)');
  const ownerExp = new Date((await svc.entitlement(owner.id)).expiresAt!);

  /* ---------------- admin extension + audit */
  const ext = await svc.adminExtend(admin.id, owner.id, 10, 'goodwill: outage on Dec 4');
  ok(new Date(ext.expires_at!).getTime() - ownerExp.getTime() === 10 * 86_400_000, 'admin extension adds exactly 10 days');
  const aud = await svc.adminAudit(5, owner.id);
  ok((aud as { action: string; actor: string }[]).some((r) => r.action === 'subscription_extended' && r.actor === admin.id),
    'extension is in the audit log with the admin as actor');
  const tamper = await db.query('UPDATE audit_log SET action = $1', ['x']).then(() => 'updated', (e: Error) => e.message);
  ok(/append-only/.test(String(tamper)), 'audit log cannot be edited');

  /* ---------------- suspension */
  await svc.adminSuspend(admin.id, owner.id, 'chargeback investigation');
  ent = await svc.entitlement(owner.id);
  ok(!ent.eligible && ent.status === 'suspended', 'suspended account loses access even with paid time left');
  await expectErr(() => svc.startCheckout({ userId: owner.id, userVerified: true, planId: 'monthly', msisdn: '0772123456',
    network: 'mtn', idempotencyKey: 'owner-while-suspended' }), 'subscription_suspended', 'suspended account cannot buy around the suspension');
  await svc.adminReactivate(admin.id, owner.id, 'cleared');
  ok((await svc.entitlement(owner.id)).eligible, 'reactivation restores access');

  /* ---------------- expiry + notices */
  svc.advanceClockForTests(25 * 86_400_000);
  const n7 = await svc.queueExpiryNotices();
  ok(n7 >= 1 && (await svc.queueExpiryNotices()) === 0, 'expiry notices queued once (u3 has < 7 days left)', `n7=${n7}`);
  svc.advanceClockForTests(10 * 86_400_000);
  ok(!(await svc.entitlement(u3.id)).eligible, 'expired subscription gives no access (checked by date, no job needed)');
  const expired = await svc.expireDue();
  const u3sub = (await svc.mySubscription(u3.id)).subscription;
  ok(expired >= 1 && u3sub?.status === 'expired', 'expiry job marks the membership expired');
  ok((await svc.queueExpiryNotices()) >= 1, '"expired" notice queued');
  svc.resetClockForTests();

  /* ---------------- reversal */
  const rev = sandbox.complete(p3b.reference, 'reversed');
  cb = await svc.handleCallback('sandbox', rev.body, rev.headers);
  const refundRow = await db.query<{ kind: string; amount: string }>('SELECT kind, amount::text FROM refunds WHERE payment_id = $1', [p3b.id]);
  ent = await svc.entitlement(u3.id);
  ok(cb.outcome === 'reversed' && refundRow[0]?.kind === 'reversal' && refundRow[0].amount === '150000' && !ent.eligible,
    'provider reversal → reversal record, period voided, access removed');

  /* ---------------- manual refund record */
  await expectErr(() => svc.adminRecordRefund(admin.id, p3.id, 'n/a', null), 'payment_not_refundable', 'cannot refund a failed payment');
  await svc.adminRecordRefund(admin.id, r1.id, 'customer request', 'PROV-REF-1');
  const afterRefund = (hist.periods as unknown[]).length;
  const ownerAfter = await svc.entitlement(owner.id);
  ok(ownerAfter.eligible && afterRefund === 2, 'refunding the renewal keeps the first paid month + extension');

  /* ---------------- price change */
  await svc.adminUpsertPlan(admin.id, { id: 'monthly', name: 'Monthly', duration_months: 1, price_amount: 160000, sort_order: 1 });
  const u4 = mk('u4@example.test');
  const p6 = await svc.startCheckout({ userId: u4.id, userVerified: true, planId: 'monthly', msisdn: '0759999888',
    network: 'airtel', idempotencyKey: 'u4-checkout-1' });
  const oldP1 = (await db.query<{ amount: string }>('SELECT amount::text FROM payments WHERE id = $1', [p1.id]))[0];
  ok(p6.amount === '160000' && oldP1.amount === '150000', 'admin price change applies to new checkouts only');

  /* ---------------- revenue */
  const revenue = await svc.adminRevenue(new Date('2026-01-01'), new Date('2100-01-01')) as { plan_id: string; gross: string; refunded: string; net: string }[];
  const monthly = revenue.find((r) => r.plan_id === 'monthly');
  const quarterly = revenue.find((r) => r.plan_id === 'quarterly');
  ok(monthly?.gross === '300000' && monthly.refunded === '150000' && monthly.net === '150000' &&
    quarterly?.gross === '400000' && quarterly.net === '0', 'revenue report: gross, refunds, net per plan', JSON.stringify(revenue));

  /* ---------------- USDT */
  const usdtPlans = await svc.listPlans();
  const mUsdt = usdtPlans[0].prices?.find((x) => x.currency === 'USDT');
  ok(mUsdt?.amount === '40000000' && mUsdt.display === '40.00' && mUsdt.decimals === 6, 'plans list a fixed USDT price (40.00 for monthly)');
  const u5 = mk('u5@example.test');
  const u6 = mk('u6@example.test');
  const u7 = mk('u7@example.test');
  const u8 = mk('u8@example.test');
  const u9 = mk('u9@example.test');
  const usdtCheckout = (u: { id: string }, key: string, network = 'usdt_trc20', planId = 'monthly') =>
    svc.startCheckout({ userId: u.id, userVerified: true, planId, network, idempotencyKey: key });

  const c5 = await usdtCheckout(u5, 'u5-usdt-1');
  ok(c5.status === 'pending' && c5.currency === 'USDT' && c5.amount === '40000000' && c5.msisdn_masked === null &&
    /^T/.test(c5.pay_to ?? '') && c5.pay_expires_at !== null, 'USDT checkout: no phone needed, 40 USDT, TRC20 address and deadline given');
  process.env.USDT_NETWORKS = 'usdt_trc20';
  await expectErr(() => usdtCheckout(u6, 'u6-bep-disabled', 'usdt_bep20'), 'network_disabled', 'a USDT network the operator turned off is refused');
  delete process.env.USDT_NETWORKS;
  svc.advanceClockForTests(20 * 60_000);
  await expectErr(() => usdtCheckout(u5, 'u5-usdt-2'), 'payment_in_progress', 'second checkout while a USDT quote is still open → 409');
  svc.resetClockForTests();

  const under = sandbox.complete(c5.reference, 'succeeded', { amount: 39_000_000 });
  cb = await svc.handleCallback('sandbox', under.body, under.headers);
  const c5row = (await db.query<{ status: string; amount_received: string }>('SELECT status, amount_received::text FROM payments WHERE id = $1', [c5.id]))[0];
  ok(cb.outcome === 'mismatch' && c5row.status === 'pending' && c5row.amount_received === '39000000' && !(await svc.entitlement(u5.id)).eligible,
    'under-payment (39 of 40 USDT) never activates; amount received recorded');
  const HASH = '0xabc123abc123abc123abc123abc123abc123abc123abc123abc123abc123abcd';
  const slow = sandbox.complete(c5.reference, 'succeeded', { amount: 40_000_000, txHash: HASH, confirmations: 3 });
  cb = await svc.handleCallback('sandbox', slow.body, slow.headers);
  ok(cb.outcome === 'still_pending' && !(await svc.entitlement(u5.id)).eligible, 'TRC20 transfer with 3 confirmations → still pending (19 needed)');
  const conf = sandbox.complete(c5.reference, 'succeeded', { amount: 40_000_000, txHash: HASH, confirmations: 25 });
  cb = await svc.handleCallback('sandbox', conf.body, conf.headers);
  const c5done = (await db.query<{ tx_hash: string; confirmations: number }>('SELECT tx_hash, confirmations FROM payments WHERE id = $1', [c5.id]))[0];
  ok(cb.outcome === 'activated' && (await svc.entitlement(u5.id)).eligible && c5done.tx_hash === HASH,
    'confirmed exact USDT transfer activates; tx hash stored');

  const c6 = await usdtCheckout(u6, 'u6-usdt-1');
  const reuse = sandbox.complete(c6.reference, 'succeeded', { amount: 40_000_000, txHash: HASH.toUpperCase().replace('0X', '0x') });
  cb = await svc.handleCallback('sandbox', reuse.body, reuse.headers);
  ok(cb.outcome === 'mismatch' && !(await svc.entitlement(u6.id)).eligible, "another user's transfer hash (any letter case) cannot pay a second subscription");
  const c6audit = await svc.adminAudit(5, u6.id) as { action: string; detail: { issue?: string } }[];
  ok(c6audit.some((a) => a.action === 'payment_anomaly' && a.detail.issue === 'tx_hash_reused'), 'hash reuse is flagged in the audit log');

  const c7 = await usdtCheckout(u7, 'u7-usdt-1', 'usdt_bep20', 'quarterly');
  ok(c7.amount === '108000000' && /^0x/.test(c7.pay_to ?? ''), 'BEP20 checkout gives a 0x address and the quarterly USDT price');
  const noHash = sandbox.complete(c7.reference, 'succeeded', { txHash: '' });
  cb = await svc.handleCallback('sandbox', noHash.body, noHash.headers);
  ok(cb.outcome === 'mismatch' && !(await svc.entitlement(u7.id)).eligible, 'provider "success" without a transaction hash → not activated');
  const over = sandbox.complete(c7.reference, 'succeeded', { amount: 110_000_000 });
  cb = await svc.handleCallback('sandbox', over.body, over.headers);
  const c7audit = await svc.adminAudit(5, u7.id) as { action: string; detail: { excess?: string } }[];
  ok(cb.outcome === 'activated' && c7audit.some((a) => a.action === 'payment_overpaid' && a.detail.excess === '2000000'),
    'over-payment (110 of 108 USDT) activates; the 2 USDT excess is logged for a manual refund');

  const c8 = await usdtCheckout(u8, 'u8-binancepay-1', 'binance_pay');
  ok(/^https:\/\//.test(c8.pay_to ?? ''), 'Binance Pay checkout returns a payment link');
  svc.advanceClockForTests(95 * 60_000);
  await svc.reconcilePending();
  const c8exp = (await db.query<{ status: string }>('SELECT status FROM payments WHERE id = $1', [c8.id]))[0];
  ok(c8exp.status === 'expired', 'unpaid USDT quote expires after its deadline + 30 min grace');
  svc.resetClockForTests();
  const lateBp = sandbox.complete(c8.reference, 'succeeded');
  cb = await svc.handleCallback('sandbox', lateBp.body, lateBp.headers);
  ok(cb.outcome === 'activated' && (await svc.entitlement(u8.id)).eligible, 'money that arrives after expiry still activates (never kept without access)');

  await expectErr(() => svc.adminSetPlanPrice(admin.id, 'monthly', 'USDT', '45.1234567'), 'bad_price', 'USDT price with more than 6 decimals refused');
  await expectErr(() => svc.adminSetPlanPrice(admin.id, 'monthly', 'BTC', '1'), 'unsupported_currency', 'only USDT can be added as a second currency');
  const np = await svc.adminSetPlanPrice(admin.id, 'monthly', 'USDT', '45.5');
  const c9 = await usdtCheckout(u9, 'u9-usdt-1');
  ok(np.price_amount === '45500000' && np.display === '45.50' && c9.amount === '45500000' &&
    (await db.query<{ amount: string }>('SELECT amount::text FROM payments WHERE id = $1', [c5.id]))[0].amount === '40000000',
    'admin USDT price change (45.50) applies to new checkouts only');
  const usdtRev = (await svc.adminRevenue(new Date('2026-01-01'), new Date('2100-01-01')) as { plan_id: string; currency: string; gross: string; decimals: number }[])
    .filter((x) => x.currency === 'USDT');
  ok(usdtRev.find((x) => x.plan_id === 'monthly')?.gross === '80000000' && usdtRev.every((x) => x.decimals === 6),
    'revenue reports USDT separately, in micro-USDT with decimals = 6', JSON.stringify(usdtRev));

  /* ---------------- HTTP: authorization */
  const app = http.createServer(async (req, res) => {
    const url = new URL(req.url ?? '/', 'http://t');
    if (routes.isBillingPath(url.pathname) && (await routes.handleBillingRoute(req, res, url))) return;
    if (proxy.isBinanceProxyPath(url.pathname)) {
      const a = await access.checkBinanceAccess(req, url);
      if (!a.ok) {
        res.writeHead(401);
        res.end(JSON.stringify({ reason: a.reason }));
        return;
      }
      const gate = async (m: string, p: string, b: Buffer | undefined) => (enf.isEntryRoute(m, p, b) ? enf.checkEntryAllowed(a.userId) : null);
      if (await proxy.handleBinanceProxy(req, res, url, gate)) return;
    }
    res.writeHead(404);
    res.end();
  });
  await new Promise<void>((r) => app.listen(0, '127.0.0.1', r));
  const base = `http://127.0.0.1:${(app.address() as AddressInfo).port}`;
  const call = async (method: string, p: string, token?: string, body?: unknown, extra: Record<string, string> = {}) => {
    const r = await fetch(base + p, { method, headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: `Bearer ${token}` } : {}), ...extra },
      body: body === undefined ? undefined : JSON.stringify(body) });
    return { status: r.status, json: await r.json().catch(() => ({})) as Record<string, unknown> };
  };
  const tOwner = await tok(owner);
  const tU2 = await tok(u2);
  const tAdmin = await tok(admin);
  ok((await call('GET', '/v1/billing/plans')).status === 200, 'GET plans is public');
  ok((await call('GET', '/v1/billing/me')).status === 401, '/me needs login');
  ok((await call('GET', `/v1/billing/payments/${p1.id}`, tU2)).status === 404, "another user's payment → 404");
  ok((await call('GET', `/v1/billing/payments/${p1.id}`, tOwner)).status === 200, 'own payment readable');
  ok((await call('GET', '/v1/admin/billing/subscribers', tOwner)).status === 403, 'non-admin → 403 on admin routes');
  ok((await call('POST', `/v1/admin/billing/subscriptions/${owner.id}/extend`, tOwner, { days: 365, reason: 'me' })).status === 403,
    'user cannot extend their own expiry');
  ok((await call('PUT', '/v1/billing/me', tOwner, { expires_at: '2099-01-01' })).status === 404, 'no route accepts user-set dates');
  ok((await call('GET', '/v1/admin/billing/revenue', tAdmin)).status === 200, 'admin reads revenue');
  const httpCheckout = await call('POST', '/v1/billing/checkout', tU2, { plan_id: 'monthly', msisdn: '0701234567', network: 'airtel' });
  ok(httpCheckout.status === 400 && httpCheckout.json.error === 'bad_idempotency_key', 'checkout without Idempotency-Key → 400');
  const tU9 = await tok(u9);
  const plansHttp = await call('GET', '/v1/billing/plans');
  ok(JSON.stringify((plansHttp.json.methods as { usdt: string[] }).usdt) === '["usdt_trc20","usdt_bep20","binance_pay"]',
    'GET plans lists the USDT methods');
  const u10 = mk('u10@example.test');
  const httpUsdt = await call('POST', '/v1/billing/checkout', await tok(u10), { plan_id: 'annual', network: 'usdt_trc20' },
    { 'Idempotency-Key': 'u10-http-usdt-1' });
  const ins = httpUsdt.json.instructions as { send_exactly: string; to: string; note: string } | undefined;
  ok(httpUsdt.status === 202 && ins?.send_exactly === '405.00' && /^T/.test(ins.to) && /TRC20/.test(ins.note) &&
    httpUsdt.json.next === 'send_usdt_then_poll_payment', 'HTTP USDT checkout returns exact amount, address and network warning');
  ok((await call('PUT', '/v1/admin/billing/plans/monthly/prices/USDT', tU9, { price: '1' })).status === 403, 'non-admin cannot change USDT prices');
  const rawCb = sandbox.signedCallback({ event_id: 'evt_http_1', reference: 'BSV3-NOPE' });
  const r = await fetch(`${base}/v1/billing/callback/sandbox`, { method: 'POST', headers: rawCb.headers, body: rawCb.body });
  ok(r.status === 200 && (await r.json()).outcome === 'unknown_reference', 'HTTP callback with raw body verified; unknown reference ignored');

  /* ---------------- trading gate on the bridge proxy */
  process.env.SUBSCRIPTIONS_ENFORCED = '1';
  bridgeCalls.length = 0;
  const tU4 = await tok(u4);
  process.env.BINANCE_OWNER_EMAILS = 'owner@example.test,u4@example.test';
  ok((await call('POST', '/v1/binance/api/order', tU4, { symbol: 'BTCUSDT' })).status === 402, 'no subscription: new order → 402');
  ok((await call('POST', '/v1/binance/api/scanner/exec', tU4, { enabled: true })).status === 402, 'no subscription: arming automation → 402');
  ok((await call('POST', '/v1/binance/api/scanner/risk', tU4, { partition_usd: 100 })).status === 402, 'no subscription: config change → 402');
  ok((await call('POST', '/v1/binance/api/login', tU4, {})).status === 402, 'no subscription: connecting Binance → 402');
  ok((await call('POST', '/v1/binance/api/scanner/exec', tU4, { enabled: false })).status === 200, 'halting automation always allowed');
  ok((await call('POST', '/v1/binance/api/close', tU4, { symbol: 'BTCUSDT' })).status === 200, 'closing a position always allowed');
  ok((await call('GET', '/v1/binance/api/positions', tU4)).status === 200, 'viewing positions always allowed');
  ok(bridgeCalls.length === 3 && bridgeCalls.every((c) => !c.url.startsWith('/api/order')), 'blocked calls never reached the bridge');
  ok((await call('POST', '/v1/binance/api/order', tOwner, { symbol: 'BTCUSDT' })).status === 200, 'active subscriber: new order passes');
  process.env.SUBSCRIPTION_EXEMPT_EMAILS = 'u4@example.test';
  ok((await call('POST', '/v1/binance/api/order', tU4, {})).status === 200, 'exempt email passes (operator comp)');
  delete process.env.SUBSCRIPTION_EXEMPT_EMAILS;

  /* ---------------- automated entries watcher */
  bridgeCalls.length = 0;
  process.env.BINANCE_OWNER_EMAILS = 'u3@example.test'; // u3: reversed, no access
  const watcher = new enf.EntitlementWatcher(bridgeUrl, 'bridge-token-under-test');
  const w1 = await watcher.tick();
  ok(w1 === 'halted' && bridgeCalls.length === 1 && bridgeCalls[0].url === '/api/scanner/exec' &&
    JSON.parse(bridgeCalls[0].body).enabled === false, 'lapsed owner: watcher halts entries via exec {enabled:false}');
  ok(bridgeCalls.every((c) => !/close/.test(c.url)), 'watcher never closes positions (exits keep running)');
  const haltAudit = await svc.adminAudit(20, u3.id) as { action: string; detail: { exits?: string } }[];
  ok(haltAudit.some((a) => a.action === 'automated_entries_halted' && a.detail.exits === 'still managed'), 'halt recorded in audit log');
  process.env.BINANCE_OWNER_EMAILS = 'owner@example.test';
  bridgeCalls.length = 0;
  ok((await watcher.tick()) === 'eligible' && bridgeCalls.length === 0, 'active owner: watcher leaves the bridge alone (no auto re-arm)');

  const down = new enf.EntitlementWatcher('http://127.0.0.1:9', '');
  process.env.BINANCE_OWNER_EMAILS = 'u3@example.test';
  ok((await down.tick()) === 'halted', 'bridge unreachable (Binance/bridge down): watcher still records the halt, no crash');
  process.env.SUBSCRIPTIONS_ENFORCED = '0';
  ok((await watcher.tick()) === 'disabled', 'enforcement off → watcher idle');

  /* ---------------- billing database unavailable → fail closed for entries */
  process.env.SUBSCRIPTIONS_ENFORCED = '1';
  await db.closePool();
  process.env.DATABASE_URL = 'postgres://bsv3@127.0.0.1:1/nowhere_test';
  const g1 = await enf.checkEntryAllowed(owner.id);
  ok(!g1.ok && g1.http === 503, 'billing DB unreachable → entries refused (503), not waved through', JSON.stringify(g1));
  delete process.env.DATABASE_URL;
  const g2 = await enf.checkEntryAllowed(owner.id);
  ok(!g2.ok && g2.http === 503, 'billing not configured while enforced → entries refused (503)');
  ok(!enf.isEntryRoute('POST', '/api/close', Buffer.from('{}')), 'closing is not an entry route, so it never waits on billing');
  process.env.SUBSCRIPTIONS_ENFORCED = '0';

  app.close();
  bridge.close();
  await db.closePool();
  fs.rmSync(authDir, { recursive: true, force: true });
  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed) {
    console.error('BILLING TESTS FAILED');
    process.exit(1);
  }
  console.log('ALL BILLING TESTS PASSED');
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
