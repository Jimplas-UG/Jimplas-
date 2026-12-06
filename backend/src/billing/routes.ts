/**
 * Billing HTTP routes on desk-api.
 *   Public:  GET  /v1/billing/plans
 *            POST /v1/billing/callback/:provider        (signature-verified, raw body)
 *   User:    GET  /v1/billing/me                       (own subscription, periods, payments, entitlement)
 *            POST /v1/billing/checkout                 (Idempotency-Key header required; mobile money or USDT)
 *            GET  /v1/billing/payments/:id             (own payments only; others 404)
 *   Admin:   /v1/admin/billing/*                       (ADMIN_EMAILS allowlist until Phase 1 roles)
 *   Sandbox: POST /v1/admin/billing/sandbox/complete   (sandbox provider, non-production only)
 * There is no route that lets a user set dates, status or mark a payment paid.
 */
import type { IncomingMessage, ServerResponse } from 'node:http';
import { verifyAccessToken } from '../auth/jwt';
import { findUserById } from '../auth/store';
import { billingConfigured } from './db';
import { enabledCryptoNetworks, getProvider, isCryptoNetwork, MOBILE_NETWORKS, SandboxProvider } from './providers';
import * as svc from './service';

const MAX_BODY = 64 * 1024;

export function isBillingPath(p: string): boolean {
  return p.startsWith('/v1/billing/') || p.startsWith('/v1/admin/billing/');
}

function send(res: ServerResponse, status: number, body: unknown) {
  res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
  res.end(JSON.stringify(body));
}

function readRaw(req: IncomingMessage): Promise<Buffer> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    let n = 0;
    req.on('data', (c: Buffer) => {
      n += c.length;
      if (n > MAX_BODY) {
        reject(new Error('body_too_large'));
        req.destroy();
        return;
      }
      chunks.push(c);
    });
    req.on('end', () => resolve(Buffer.concat(chunks)));
    req.on('error', reject);
  });
}

async function readJson(req: IncomingMessage): Promise<Record<string, unknown>> {
  const raw = await readRaw(req);
  if (!raw.length) return {};
  const v = JSON.parse(raw.toString('utf8'));
  return v && typeof v === 'object' ? (v as Record<string, unknown>) : {};
}

async function currentUser(req: IncomingMessage) {
  const h = String(req.headers.authorization ?? '');
  const token = h.toLowerCase().startsWith('bearer ') ? h.slice(7).trim() : String(req.headers['x-user-token'] ?? '');
  if (!token) return null;
  const claims = await verifyAccessToken(token);
  return claims ? findUserById(claims.sub) : null;
}

function isAdmin(email: string): boolean {
  const admins = (process.env.ADMIN_EMAILS ?? '').split(',').map((s) => s.trim().toLowerCase()).filter(Boolean);
  return !!email && admins.includes(email.toLowerCase());
}

function isProduction(): boolean {
  return process.env.PRODUCTION_MODE === '1' || process.env.NODE_ENV === 'production';
}

export async function handleBillingRoute(req: IncomingMessage, res: ServerResponse, url: URL): Promise<boolean> {
  const p = url.pathname;
  if (!isBillingPath(p)) return false;
  if (!billingConfigured()) {
    send(res, 503, { error: 'billing_unavailable' });
    return true;
  }
  const method = req.method ?? 'GET';
  try {
    /* ---------------- public */
    if (method === 'GET' && p === '/v1/billing/plans') {
      send(res, 200, { plans: await svc.listPlans(true), methods: { mobile_money: MOBILE_NETWORKS, usdt: enabledCryptoNetworks() } });
      return true;
    }
    const cb = /^\/v1\/billing\/callback\/([a-z0-9_]{2,32})$/.exec(p);
    if (method === 'POST' && cb) {
      const raw = await readRaw(req);
      const out = await svc.handleCallback(cb[1], raw, req.headers);
      send(res, out.http, { ok: out.http === 200, outcome: out.outcome });
      return true;
    }

    /* ---------------- signed-in user */
    const user = await currentUser(req);
    if (!user) {
      send(res, 401, { error: 'login_required' });
      return true;
    }
    const verified = !!(user.emailVerified || user.phoneVerified);

    if (p.startsWith('/v1/billing/')) {
      if (method === 'GET' && p === '/v1/billing/me') {
        const mine = await svc.mySubscription(user.id);
        send(res, 200, { ...mine, entitlement: await svc.entitlement(user.id, user.email), account_verified: verified });
        return true;
      }
      if (method === 'POST' && p === '/v1/billing/checkout') {
        const body = await readJson(req);
        const payment = await svc.startCheckout({
          userId: user.id,
          userVerified: verified,
          planId: String(body.plan_id ?? ''),
          msisdn: String(body.msisdn ?? ''),
          network: String(body.network ?? ''),
          idempotencyKey: String(req.headers['idempotency-key'] ?? ''),
        });
        const { user_id: _u, ...safe } = payment as unknown as Record<string, unknown>;
        const usdt = isCryptoNetwork(payment.network);
        send(res, payment.status === 'failed' ? 402 : 202, {
          payment: safe,
          next: payment.status === 'failed' ? 'retry' : usdt ? 'send_usdt_then_poll_payment' : 'approve_on_phone_then_poll_payment',
          ...(usdt && payment.status !== 'failed' ? {
            instructions: {
              send_exactly: svc.formatAmount(payment.amount, payment.currency),
              currency: payment.currency,
              network: payment.network,
              to: payment.pay_to,
              before: payment.pay_expires_at,
              note: payment.network === 'binance_pay'
                ? 'Open the link and pay with Binance Pay.'
                : `Send on ${payment.network === 'usdt_trc20' ? 'TRON (TRC20)' : 'BNB Smart Chain (BEP20)'} only. Other networks are lost.`,
            },
          } : {}),
        });
        return true;
      }
      const pm = /^\/v1\/billing\/payments\/([0-9a-fA-F-]{36})$/.exec(p);
      if (method === 'GET' && pm) {
        const payment = await svc.myPayment(user.id, pm[1]);
        if (!payment) send(res, 404, { error: 'not_found' });
        else send(res, 200, { payment, entitlement: await svc.entitlement(user.id, user.email) });
        return true;
      }
      send(res, 404, { error: 'not_found' });
      return true;
    }

    /* ---------------- admin */
    if (!isAdmin(user.email)) {
      send(res, 403, { error: 'admin_only' });
      return true;
    }
    const a = p.replace('/v1/admin/billing', '');
    if (method === 'GET' && a === '/subscribers') {
      send(res, 200, { subscribers: await svc.adminListSubscribers(url.searchParams.get('status') ?? undefined) });
      return true;
    }
    if (method === 'GET' && a === '/payments') {
      send(res, 200, { payments: await svc.adminListPayments(url.searchParams.get('status') ?? undefined) });
      return true;
    }
    if (method === 'GET' && a === '/plans') {
      send(res, 200, { plans: await svc.listPlans(false) });
      return true;
    }
    const plan = /^\/plans\/([a-z0-9_]{2,32})$/.exec(a);
    if (method === 'PUT' && plan) {
      const b = await readJson(req);
      send(res, 200, {
        plan: await svc.adminUpsertPlan(user.id, {
          id: plan[1],
          name: String(b.name ?? plan[1]),
          duration_months: Number(b.duration_months),
          price_amount: Number(b.price_amount),
          currency: b.currency ? String(b.currency) : undefined,
          active: b.active === undefined ? true : !!b.active,
          sort_order: b.sort_order === undefined ? 0 : Number(b.sort_order),
        }),
      });
      return true;
    }
    const price = /^\/plans\/([a-z0-9_]{2,32})\/prices\/([A-Z]{3,5})$/.exec(a);
    if (method === 'PUT' && price) {
      const b = await readJson(req);
      send(res, 200, { price: await svc.adminSetPlanPrice(user.id, price[1], price[2], b.price, b.active === undefined ? true : !!b.active) });
      return true;
    }
    const subAct = /^\/subscriptions\/([0-9a-fA-F-]{36})\/(extend|suspend|reactivate|cancel)$/.exec(a);
    if (method === 'POST' && subAct) {
      const b = await readJson(req);
      const reason = String(b.reason ?? '');
      const [, uid, act] = subAct;
      const sub =
        act === 'extend' ? await svc.adminExtend(user.id, uid, Number(b.days), reason)
          : act === 'suspend' ? await svc.adminSuspend(user.id, uid, reason)
            : act === 'reactivate' ? await svc.adminReactivate(user.id, uid, reason)
              : await svc.adminCancel(user.id, uid, reason);
      send(res, 200, { subscription: sub });
      return true;
    }
    const payAct = /^\/payments\/([0-9a-fA-F-]{36})\/(verify|refund)$/.exec(a);
    if (method === 'POST' && payAct) {
      if (payAct[2] === 'verify') {
        send(res, 200, { outcome: await svc.adminVerifyPayment(user.id, payAct[1]) });
      } else {
        const b = await readJson(req);
        send(res, 200, await svc.adminRecordRefund(user.id, payAct[1], String(b.reason ?? ''), b.provider_ref ? String(b.provider_ref) : null));
      }
      return true;
    }
    if (method === 'GET' && a === '/revenue') {
      const from = new Date(url.searchParams.get('from') ?? '2026-01-01');
      const to = new Date(url.searchParams.get('to') ?? '2100-01-01');
      if (Number.isNaN(from.getTime()) || Number.isNaN(to.getTime())) {
        send(res, 400, { error: 'bad_dates' });
        return true;
      }
      send(res, 200, { revenue: await svc.adminRevenue(from, to) });
      return true;
    }
    if (method === 'GET' && a === '/expiring') {
      send(res, 200, { expiring: await svc.adminExpiring(Number(url.searchParams.get('days') ?? 7)) });
      return true;
    }
    if (method === 'GET' && a === '/audit') {
      send(res, 200, {
        audit: await svc.adminAudit(Number(url.searchParams.get('limit') ?? 200), url.searchParams.get('user_id') ?? undefined),
      });
      return true;
    }
    if (method === 'POST' && a === '/sandbox/complete') {
      const provider = getProvider('sandbox');
      if (isProduction() || !(provider instanceof SandboxProvider)) {
        send(res, 404, { error: 'not_found' });
        return true;
      }
      const b = await readJson(req);
      const outcome = String(b.outcome ?? '') as 'succeeded' | 'failed' | 'reversed';
      const amount = b.amount === undefined ? undefined : Number(b.amount); // minor units, to simulate under/over-payment
      if (!['succeeded', 'failed', 'reversed'].includes(outcome)) {
        send(res, 400, { error: 'bad_outcome' });
        return true;
      }
      let cbk;
      try {
        cbk = provider.complete(String(b.reference ?? ''), outcome, amount === undefined ? {} : { amount });
      } catch {
        send(res, 404, { error: 'unknown_reference' });
        return true;
      }
      const out = await svc.handleCallback('sandbox', cbk.body, cbk.headers);
      send(res, 200, { outcome: out.outcome });
      return true;
    }
    send(res, 404, { error: 'not_found' });
    return true;
  } catch (e) {
    if (e instanceof svc.BillingError) {
      send(res, e.http, { error: e.code, detail: e.message !== e.code ? e.message : undefined });
    } else if (e instanceof SyntaxError) {
      send(res, 400, { error: 'bad_json' });
    } else {
      console.error('[billing] route error', e instanceof Error ? e.message : e);
      send(res, 500, { error: 'internal_error' });
    }
    return true;
  }
}
