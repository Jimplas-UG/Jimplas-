/**
 * Phase 0 (S1/S2): only the account owner reaches /v1/binance/*.
 *   npx tsx scripts/test-binance-access.ts
 * Uses a throwaway AUTH_DATA_DIR; never touches backend/auth/data.
 */
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import type { IncomingMessage } from 'node:http';

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'bsv3-access-'));
process.env.AUTH_DATA_DIR = dir;
process.env.AUTH_JWT_SECRET = 'test-secret-for-binance-access-0123456789';
process.env.DESK_API_KEY = 'desk-key-under-test';
delete process.env.PRODUCTION_MODE;
delete process.env.NODE_ENV;
process.env.MULTIUSER_ENABLED = '0';

async function main() {
  const store = await import('../src/auth/store');
  const jwt = await import('../src/auth/jwt');
  const access = await import('../src/binanceAccess');

  const owner = store.createUser({
    email: 'owner@example.test', phone: null, fullName: 'Owner', passwordHash: null, emailVerified: true,
    phoneVerified: false, avatarUrl: null, providers: {}, termsAcceptedAt: null,
  });
  const other = store.createUser({
    email: 'other@example.test', phone: null, fullName: 'Other', passwordHash: null, emailVerified: true,
    phoneVerified: false, avatarUrl: null, providers: {}, termsAcceptedAt: null,
  });
  const ownerTok = await jwt.signAccessToken(owner.id, owner.email);
  const otherTok = await jwt.signAccessToken(other.id, other.email);

  function req(headers: Record<string, string> = {}, remote = '203.0.113.9'): IncomingMessage {
    return { headers, socket: { remoteAddress: remote } } as unknown as IncomingMessage;
  }
  const u = (q = '') => new URL(`http://desk/v1/binance/api/status${q}`);

  let failed = 0;
  async function check(name: string, r: IncomingMessage, url: URL, want: boolean) {
    const got = await access.checkBinanceAccess(r, url);
    const ok = got.ok === want;
    if (!ok) failed++;
    console.log(`${ok ? 'OK  ' : 'FAIL'} ${name} -> ${got.ok ? `allowed via ${got.via}` : `denied (${got.reason})`}`);
  }

  process.env.BINANCE_OWNER_EMAILS = 'OWNER@example.test';
  delete process.env.BINANCE_ROUTE_AUTH;
  await check('owner JWT as Bearer', req({ authorization: `Bearer ${ownerTok}` }), u(), true);
  await check('owner JWT in X-User-Token', req({ 'x-user-token': ownerTok }), u(), true);
  await check('owner JWT in ws ?access_token=', req(), u(`?access_token=${ownerTok}`), true);
  await check('non-owner JWT', req({ authorization: `Bearer ${otherTok}` }), u(), false);
  await check('garbage JWT', req({ authorization: 'Bearer a.b.c' }), u(), false);
  await check('shared desk key, strict mode', req({ authorization: 'Bearer desk-key-under-test' }), u(), false);
  await check('desk key in ws ?token=, strict mode', req(), u('?token=desk-key-under-test'), false);
  await check('no credentials', req(), u(), false);
  await check('loopback, desk key configured', req({}, '127.0.0.1'), u(), false);

  process.env.BINANCE_ROUTE_AUTH = 'owner_jwt_or_desk_key';
  await check('desk key, rollout mode', req({ authorization: 'Bearer desk-key-under-test' }), u(), true);
  await check('wrong desk key, rollout mode', req({ authorization: 'Bearer desk-key-under-tesX' }), u(), false);
  await check('non-owner JWT still denied in rollout mode', req({ 'x-user-token': otherTok }), u(), false);
  await check('expired JWT + desk key, rollout mode (new APK)', req({ 'x-user-token': 'a.b.c', authorization: 'Bearer desk-key-under-test' }), u(), true);
  delete process.env.BINANCE_ROUTE_AUTH;
  await check('expired JWT + desk key, strict mode', req({ 'x-user-token': 'a.b.c', authorization: 'Bearer desk-key-under-test' }), u(), false);
  process.env.DESK_API_KEY = '';
  await check('bad JWT from loopback dev is not waved through', req({ 'x-user-token': 'a.b.c' }, '127.0.0.1'), u(), false);
  process.env.DESK_API_KEY = 'desk-key-under-test';

  delete process.env.BINANCE_ROUTE_AUTH;
  process.env.BINANCE_OWNER_EMAILS = '';
  await check('empty allowlist denies the owner too', req({ authorization: `Bearer ${ownerTok}` }), u(), false);
  process.env.BINANCE_OWNER_USER_IDS = owner.id;
  await check('owner by user id', req({ authorization: `Bearer ${ownerTok}` }), u(), true);

  process.env.DESK_API_KEY = '';
  await check('no desk key: loopback dev allowed', req({}, '127.0.0.1'), u(), true);
  await check('no desk key: LAN caller denied (S2)', req({}, '192.168.1.20'), u(), false);
  process.env.PRODUCTION_MODE = '1';
  await check('no desk key + production: loopback denied', req({}, '127.0.0.1'), u(), false);

  delete process.env.PRODUCTION_MODE;
  process.env.DESK_API_KEY = 'desk-key-under-test';
  process.env.BINANCE_OWNER_EMAILS = 'OWNER@example.test';
  process.env.MULTIUSER_ENABLED = '1';
  await check('multiuser: non-owner verified JWT allowed', req({ 'x-user-token': otherTok }), u(), true);
  await check('multiuser: owner JWT still allowed', req({ authorization: `Bearer ${ownerTok}` }), u(), true);
  const ownerVia = await access.checkBinanceAccess(req({ authorization: `Bearer ${ownerTok}` }), u());
  if (ownerVia.via !== 'owner_jwt') {
    failed++;
    console.log(`FAIL multiuser owner stays on singleton desk -> via=${ownerVia.via}`);
  } else {
    console.log('OK   multiuser owner via=owner_jwt (singleton desk, not a worker)');
  }
  process.env.BINANCE_ROUTE_AUTH = 'owner_jwt_or_desk_key';
  await check('multiuser: shared desk key cannot map to a worker', req({ authorization: 'Bearer desk-key-under-test' }), u(), false);
  const unverified = store.createUser({
    email: 'raw@example.test', phone: null, fullName: 'Raw', passwordHash: null, emailVerified: false,
    phoneVerified: false, avatarUrl: null, providers: {}, termsAcceptedAt: null,
  });
  const unverifiedTok = await jwt.signAccessToken(unverified.id, unverified.email);
  await check('multiuser: unverified signed-in JWT can connect', req({ 'x-user-token': unverifiedTok }), u(), true);
  const gotOther = await access.checkBinanceAccess(req({ 'x-user-token': otherTok }), u());
  if (gotOther.via !== 'user_jwt' || gotOther.userId !== other.id) {
    failed++;
    console.log(`FAIL multiuser via/userId -> via=${gotOther.via} userId=${gotOther.userId}`);
  } else {
    console.log('OK   multiuser via=user_jwt and userId is the caller');
  }
  process.env.MULTIUSER_ENABLED = '0';
  delete process.env.BINANCE_ROUTE_AUTH;
  await check('flag off: non-owner denied again', req({ 'x-user-token': otherTok }), u(), false);

  fs.rmSync(dir, { recursive: true, force: true });
  if (failed) {
    console.error(`${failed} BINANCE ACCESS TEST(S) FAILED`);
    process.exit(1);
  }
  console.log('ALL BINANCE ACCESS TESTS PASSED');
}

void main();
