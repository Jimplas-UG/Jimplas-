/**
 * Who may reach the Binance bridge through desk-api (/v1/binance/*, HTTP and WebSocket).
 *
 * Phase 0 of the multi-user plan (docs/multi-user/01-AUDIT-AND-PLAN.md, findings S1/S2):
 * the bridge trades one account, so only the account owner may use it. The caller must send a
 * valid user access JWT for a user on the owner allowlist. The shared DESK_API_KEY is accepted only
 * while BINANCE_ROUTE_AUTH=owner_jwt_or_desk_key (rollout window for APKs built before this change).
 *
 * Env:
 *   BINANCE_ROUTE_AUTH      owner_jwt (default) | owner_jwt_or_desk_key
 *   BINANCE_OWNER_EMAILS    comma list, case-insensitive
 *   BINANCE_OWNER_USER_IDS  comma list of user ids
 *   MULTIUSER_ENABLED       1 = any verified JWT is routed to that user's worker
 * An empty allowlist denies every JWT caller when the flag is off (fail closed).
 */
import type { IncomingMessage } from 'node:http';
import { verifyAccessToken } from './auth/jwt';
import { findUserById } from './auth/store';

export type BinanceAccessMode = 'owner_jwt' | 'owner_jwt_or_desk_key';

export interface BinanceAccessResult {
  ok: boolean;
  via?: 'owner_jwt' | 'user_jwt' | 'desk_key' | 'local_dev';
  userId?: string;
  reason?: string;
}

export function multiuserEnabled(): boolean {
  // Product default: each signed-in APK user may connect their own Binance key.
  // Set MULTIUSER_ENABLED=0 to restore the single-owner desk.
  const raw = (process.env.MULTIUSER_ENABLED ?? '1').trim().toLowerCase();
  return raw !== '0' && raw !== 'false' && raw !== 'off' && raw !== 'no';
}

/** Non-owner app users get an isolated worker. The owner keep the singleton :8766 desk. */
export function usesPersonalWorker(access: Pick<BinanceAccessResult, 'ok' | 'via' | 'userId'>): boolean {
  return !!access.ok && multiuserEnabled() && access.via === 'user_jwt' && !!access.userId;
}

function list(name: string): string[] {
  return (process.env[name] ?? '')
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
}

export function binanceAccessMode(): BinanceAccessMode {
  const raw = (process.env.BINANCE_ROUTE_AUTH ?? '').trim().toLowerCase();
  return raw === 'owner_jwt_or_desk_key' ? 'owner_jwt_or_desk_key' : 'owner_jwt';
}

export function isProductionDesk(): boolean {
  return process.env.PRODUCTION_MODE === '1' || process.env.NODE_ENV === 'production';
}

/** Loopback caller with no desk key configured, outside production: local development only. */
export function isLocalDevRequest(req: IncomingMessage): boolean {
  if (isProductionDesk()) return false;
  if ((process.env.DESK_API_KEY ?? '').trim()) return false;
  const addr = req.socket?.remoteAddress ?? '';
  return addr === '127.0.0.1' || addr === '::1' || addr === '::ffff:127.0.0.1';
}

function bearer(req: IncomingMessage): string {
  const h = String(req.headers.authorization ?? '');
  return h.toLowerCase().startsWith('bearer ') ? h.slice(7).trim() : '';
}

function userTokenFrom(req: IncomingMessage, url?: URL): string {
  const header = String(req.headers['x-user-token'] ?? '').trim();
  if (header) return header;
  const q = url?.searchParams.get('access_token')?.trim();
  if (q) return q;
  const b = bearer(req);
  // A JWT has two dots; the desk key is an opaque secret.
  return b.split('.').length === 3 ? b : '';
}

function deskKeyFrom(req: IncomingMessage, url?: URL): string {
  const b = bearer(req);
  if (b && b.split('.').length !== 3) return b;
  return url?.searchParams.get('token')?.trim() ?? '';
}

export function isOwner(userId: string, email: string): boolean {
  const ids = list('BINANCE_OWNER_USER_IDS');
  const emails = list('BINANCE_OWNER_EMAILS').map((e) => e.toLowerCase());
  if (!ids.length && !emails.length) return false;
  return ids.includes(userId) || (!!email && emails.includes(email.toLowerCase()));
}

export async function checkBinanceAccess(req: IncomingMessage, url?: URL): Promise<BinanceAccessResult> {
  let denied = '';
  const token = userTokenFrom(req, url);
  if (token) {
    const claims = await verifyAccessToken(token);
    const user = claims ? findUserById(claims.sub) : null;
    if (!claims) denied = 'invalid_or_expired_user_token';
    else if (!user) denied = 'unknown_user';
    else if (isOwner(user.id, user.email)) return { ok: true, via: 'owner_jwt', userId: user.id };
    else if (multiuserEnabled()) {
      // Register issues a JWT immediately (email may still be unverified). Identity is the login.
      return { ok: true, via: 'user_jwt', userId: user.id };
    } else denied = 'not_account_owner';
  }

  // Rollout window only: old APKs send the shared key. Disabled in multi-user mode
  // because a shared key cannot be routed to a specific trader's worker.
  const deskKey = (process.env.DESK_API_KEY ?? '').trim();
  if (!multiuserEnabled() && binanceAccessMode() === 'owner_jwt_or_desk_key' && deskKey) {
    const sent = deskKeyFrom(req, url);
    if (sent && sent.length === deskKey.length && timingSafeEqualStr(sent, deskKey)) {
      return { ok: true, via: 'desk_key' };
    }
  }

  if (!denied && isLocalDevRequest(req)) return { ok: true, via: 'local_dev' };
  return { ok: false, reason: denied || 'owner_login_required' };
}

function timingSafeEqualStr(a: string, b: string): boolean {
  let diff = a.length ^ b.length;
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    diff |= (a.charCodeAt(i) || 0) ^ (b.charCodeAt(i) || 0);
  }
  return diff === 0;
}
