/**
 * Private desk API — strategy engine runs here only (not in Expo bundle when remote mode on).
 * Start: npm run desk-api
 * Env: DESK_API_PORT=8791, DESK_API_KEY=your-secret
 */
import http from 'node:http';
import { computeBilshenzSnapshot, defaultBilshenzConfig } from '../engine';
import type { BilshenzEngineConfig, EquityRiskContext, MarketBundle } from '../engine/types';
import { canExecuteTrade } from '../broker/tradeExecutionGates';
import { publicBlockReason } from '../security/publicLabels';
import { handleValidationRoute } from './validationRoutes';
import { handleBinanceProxy, isBinanceProxyPath } from './binanceProxy';
import { binanceAccessMode, checkBinanceAccess, isLocalDevRequest, multiuserEnabled, usesPersonalWorker } from './binanceAccess';
import { connectWorker, getWorker, stopWorker, workerHttpBase, workerWsBase } from './supervisorClient';
import { handleBillingRoute, isBillingPath } from './billing/routes';
import { handleOtaRoute, isOtaPath } from './otaUpdates';
import { checkEntryAllowed, EntitlementWatcher, isEntryRoute, subscriptionsEnforced } from './billing/enforcement';
import { billingConfigured, migrate } from './billing/db';
import { initProvidersFromEnv } from './billing/providers';
import { expireDue, queueExpiryNotices, reconcilePending } from './billing/service';
import { attachBinanceWebSocketProxy } from './binanceWsProxy';
import { handleAuthRoute, isAuthPath } from './auth/routes';
import { isStrategyFreezeEnforced, mergeFrozenDeskCfg, verifyFrozenStrategy } from '../strategy/frozenProduction';
import * as fs from 'node:fs';
import * as path from 'node:path';
import { fileURLToPath } from 'node:url';

const BACKEND_ROOT = path.join(path.dirname(fileURLToPath(import.meta.url)), '..');
const REPO_ROOT = path.join(BACKEND_ROOT, '..');
const DIST_DIR = path.join(REPO_ROOT, 'frontend', 'dist');
const MANIFEST_PATHS = [
  path.join(DIST_DIR, 'release-manifest.json'),
  '/opt/bilshenz/frontend/dist/release-manifest.json',
];

type ReleaseManifest = {
  versionName?: string;
  versionCode?: number;
  gitCommit?: string;
  gitShort?: string;
  buildTime?: string;
  apkFile?: string;
  sha256?: string;
  sizeBytes?: number;
  deskApiUrl?: string;
  binanceApiUrl?: string;
};

function readReleaseManifest(): ReleaseManifest | null {
  for (const mp of MANIFEST_PATHS) {
    try {
      if (!fs.existsSync(mp)) continue;
      return JSON.parse(fs.readFileSync(mp, 'utf8')) as ReleaseManifest;
    } catch {
      /* skip */
    }
  }
  return null;
}

function distApkCandidates(): string[] {
  const manifest = readReleaseManifest();
  const fromManifest = manifest?.apkFile
    ? [path.join(DIST_DIR, manifest.apkFile), path.join('/opt/bilshenz/frontend/dist', manifest.apkFile)]
    : [];
  return [
    ...fromManifest,
    process.env.BILSHENZ_APK_PATH?.trim(),
    path.join(DIST_DIR, 'bilshenz.apk'),
    path.join(DIST_DIR, 'bilshenz-release.apk'),
    path.join(DIST_DIR, 'bilshenz-release-signed.apk'),
    '/opt/bilshenz/frontend/dist/bilshenz.apk',
    '/opt/bilshenz/frontend/dist/bilshenz-release.apk',
  ].filter((p): p is string => !!p);
}

function resolveApkPath(): string | null {
  for (const p of distApkCandidates()) {
    try {
      if (!fs.existsSync(p)) continue;
      const real = fs.realpathSync(p);
      if (fs.statSync(real).isFile()) return real;
    } catch {
      /* skip */
    }
  }
  return null;
}

function serveInstallHtml(res: http.ServerResponse, apkPath: string | null, manifest: ReleaseManifest | null): void {
  const version = manifest?.versionName ?? '?';
  const build = manifest?.buildTime ?? '';
  const apkHref = '/download/bilshenz.apk';
  const ready = !!apkPath;
  const html = `<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>Bilshenz APK v${version}</title>
<style>
body{font-family:system-ui,sans-serif;background:#0a0a0f;color:#eee;margin:0;padding:24px;line-height:1.5}
.card{max-width:420px;margin:40px auto;padding:24px;border:1px solid #333;border-radius:16px;background:#12121a}
h1{font-size:1.25rem;margin:0 0 8px}
.sub{color:#888;font-size:.9rem;margin-bottom:20px}
.btn{display:block;text-align:center;padding:16px 20px;border-radius:12px;font-weight:700;text-decoration:none;font-size:1.05rem}
.btn.ok{background:#6c5ce7;color:#fff}
.btn.off{background:#333;color:#888;pointer-events:none}
.meta{font-size:.8rem;color:#666;margin-top:16px}
</style></head><body>
<div class="card">
<h1>Bilshenz v${version}</h1>
<p class="sub">${ready ? 'Install on your phone, create your own login, then connect your Binance Futures API. Each trader has a separate book.' : 'APK build in progress — refresh in a few minutes.'}</p>
<a class="btn ${ready ? 'ok' : 'off'}" href="${apkHref}">${ready ? 'Download &amp; install APK' : 'APK not ready yet'}</a>
<p class="meta">Build: ${build}<br/>Uninstall any old Bilshenz app first. Do not share API keys between phones.</p>
</div></body></html>`;
  res.writeHead(ready ? 200 : 503, {
    'Content-Type': 'text/html; charset=utf-8',
    'Cache-Control': 'no-store',
  });
  res.end(html);
}

function serveApkDownload(
  req: http.IncomingMessage,
  res: http.ServerResponse,
  apkPath: string,
  downloadName?: string,
): void {
  let realPath = apkPath;
  try {
    realPath = fs.realpathSync(apkPath);
  } catch {
    /* use apkPath */
  }
  const stat = fs.statSync(realPath);
  const total = stat.size;
  const manifest = readReleaseManifest();
  // Short filename (long names hang some download managers) but unique per build, so the phone never
  // opens an older copy that Chrome saved as "bilshenz (1).apk".
  const fname = manifest?.versionCode != null ? `bilshenz-${manifest.versionCode}.apk` : 'bilshenz.apk';
  const baseHeaders: Record<string, string | number> = {
    'Content-Type': 'application/vnd.android.package-archive',
    'Content-Disposition': `attachment; filename="${fname}"`,
    'Accept-Ranges': 'bytes',
    'Cache-Control': 'no-store, no-cache, must-revalidate',
    Pragma: 'no-cache',
    Connection: 'close',
    'X-Content-Type-Options': 'nosniff',
    'X-Bilshenz-Build': manifest?.buildTime ?? '',
    'X-Bilshenz-Commit': manifest?.gitShort ?? manifest?.gitCommit ?? '',
    'X-Bilshenz-Version': manifest?.versionName ?? '',
    'X-Bilshenz-VersionCode': manifest?.versionCode != null ? String(manifest.versionCode) : '',
    'X-Bilshenz-SHA256': manifest?.sha256 ?? '',
    'X-Bilshenz-File': downloadName || manifest?.apkFile || path.basename(realPath),
  };

  const range = String(req.headers.range ?? '');
  const rangeMatch = /^bytes=(\d+)-(\d*)$/i.exec(range);
  if (rangeMatch) {
    const start = Number(rangeMatch[1]);
    const end = rangeMatch[2] ? Number(rangeMatch[2]) : total - 1;
    if (start >= total || end >= total || start > end) {
      res.writeHead(416, {
        'Content-Range': `bytes */${total}`,
        Connection: 'close',
      });
      res.end();
      return;
    }
    const chunk = end - start + 1;
    res.writeHead(206, {
      ...baseHeaders,
      'Content-Length': chunk,
      'Content-Range': `bytes ${start}-${end}/${total}`,
    });
    if (req.method === 'HEAD') {
      res.end();
      return;
    }
    const stream = fs.createReadStream(realPath, { start, end });
    stream.on('error', () => {
      if (!res.headersSent) res.writeHead(500);
      res.end();
    });
    stream.on('end', () => {
      if (!res.writableEnded) res.end();
    });
    stream.pipe(res);
    return;
  }

  res.writeHead(200, {
    ...baseHeaders,
    'Content-Length': total,
  });
  if (req.method === 'HEAD') {
    res.end();
    return;
  }
  // Buffered send — avoids mobile browsers stuck at 100% on slow stream close.
  try {
    const buf = fs.readFileSync(realPath);
    if (buf.length !== total) {
      res.writeHead(500, { 'Content-Type': 'text/plain', Connection: 'close' });
      res.end('apk_size_mismatch');
      return;
    }
    res.end(buf);
  } catch {
    if (!res.headersSent) res.writeHead(500, { Connection: 'close' });
    res.end();
  }
}

const PORT = Number(process.env.DESK_API_PORT) || 8791;
const API_KEY = process.env.DESK_API_KEY?.trim() || '';

type DeskPrefs = {
  spread?: number;
  geoRisk?: 'LOW' | 'MEDIUM' | 'HIGH';
  newsActive?: boolean;
  nfpBlackout?: boolean;
  maxDailyTrades?: number;
  simUsdPerEnginePip?: number;
};

function mergeCfg(prefs: DeskPrefs): BilshenzEngineConfig {
  if (isStrategyFreezeEnforced()) {
    const frozen = mergeFrozenDeskCfg(prefs.spread);
    const check = verifyFrozenStrategy(BACKEND_ROOT, frozen);
    if (!check.ok) {
      throw new Error(`Strategy freeze: ${check.errors.join('; ')}`);
    }
    return {
      ...frozen,
      simUsdPerEnginePip:
        prefs.simUsdPerEnginePip != null && prefs.simUsdPerEnginePip > 0
          ? prefs.simUsdPerEnginePip
          : frozen.simUsdPerEnginePip,
    };
  }
  const cap = Number.isFinite(prefs.maxDailyTrades)
    ? Math.max(1, Math.min(10, Math.floor(prefs.maxDailyTrades!)))
    : defaultBilshenzConfig.maxDailyTrades;
  const simUsd =
    prefs.simUsdPerEnginePip != null && prefs.simUsdPerEnginePip > 0
      ? prefs.simUsdPerEnginePip
      : defaultBilshenzConfig.simUsdPerEnginePip;
  return {
    ...defaultBilshenzConfig,
    currentSpreadPips: prefs.spread ?? defaultBilshenzConfig.currentSpreadPips,
    geoRisk: prefs.geoRisk ?? 'LOW',
    newsActive: !!prefs.newsActive,
    nfpBlackout: !!prefs.nfpBlackout,
    maxDailyTrades: cap,
    simUsdPerEnginePip: simUsd,
  };
}

function sanitizeForClient(raw: ReturnType<typeof computeBilshenzSnapshot>, geoRisk?: string) {
  const trade = raw.trade;
  const side = trade?.side === 'BUY' ? 'BUY' : trade?.side === 'SELL' ? 'SELL' : 'WAIT';
  const status =
    side === 'WAIT' ? 'WAIT' : trade?.allowed ? 'READY' : 'BLOCKED';
  const riskLevel =
    raw.risk?.geoHigh || geoRisk === 'HIGH'
      ? 'HIGH'
      : raw.risk?.geoMedium || geoRisk === 'MEDIUM'
        ? 'MEDIUM'
        : raw.risk?.chopZone || raw.risk?.yieldHigh
          ? 'MEDIUM'
          : 'LOW';

  return {
    asOf: raw.asOf,
    session: {
      inSession: !!raw.session?.inSession,
      sessionLabel: raw.session?.sessionLabel ?? 'STANDBY',
      preLondon: !!raw.session?.preLondon,
      london: !!raw.session?.london,
      newYork: !!raw.session?.newYork,
    },
    trade: {
      allowed: !!trade?.allowed && status === 'READY',
      side: side === 'WAIT' ? null : side,
      entry: trade?.entry ?? null,
      sl: trade?.sl ?? null,
      tp1: trade?.tp1 ?? null,
      rr: trade?.rr ?? null,
      confidencePct: trade?.confidencePct ?? 0,
      status,
      statusLine:
        status === 'READY'
          ? 'Signal active — execution permitted'
          : status === 'BLOCKED'
            ? 'Signal blocked — stand by'
            : 'Scanning market — no active signal',
    },
    winRate: {
      totalWins: raw.winRate?.totalWins ?? 0,
      totalLosses: raw.winRate?.totalLosses ?? 0,
      winRatePct: raw.winRate?.winRatePct ?? 0,
    },
    risk: { riskLevel, atrMode: raw.risk?.atrMode?.split('—')[0]?.trim() ?? '—' },
    signals: {
      anyBuy: !!raw.signals?.anyBuy,
      anySell: !!raw.signals?.anySell,
      p1Buy: !!raw.signals?.p1Buy,
      p1Sell: !!raw.signals?.p1Sell,
      p2Buy: !!raw.signals?.p2Buy,
      p2Sell: !!raw.signals?.p2Sell,
      p3Buy: !!raw.signals?.p3Buy,
      p3Sell: !!raw.signals?.p3Sell,
    },
    _internal: {
      gates: raw.gates,
      blocks: trade?.blocks ?? [],
    },
  };
}

function authOk(req: http.IncomingMessage): boolean {
  // No key configured: loopback callers outside production only (S2 — was open to the whole LAN).
  if (!API_KEY) return isLocalDevRequest(req);
  const h = req.headers.authorization ?? '';
  return h === `Bearer ${API_KEY}`;
}

const MAX_BODY_BYTES = 512 * 1024; // 512 KB max request body

function readJson<T>(req: http.IncomingMessage): Promise<T> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    let totalLen = 0;
    req.on('data', (c) => {
      totalLen += c.length;
      if (totalLen > MAX_BODY_BYTES) {
        req.destroy();
        reject(new Error('Request body too large'));
        return;
      }
      chunks.push(c);
    });
    req.on('end', () => {
      try {
        resolve(JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}'));
      } catch (e) {
        reject(e);
      }
    });
    req.on('error', reject);
  });
}

const server = http.createServer(async (req, res) => {
  const corsOrigins = (process.env.CORS_ORIGINS || '*')
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
  const reqOrigin = String(req.headers.origin || '');
  const allowOrigin =
    corsOrigins.includes('*') || !reqOrigin
      ? corsOrigins.includes('*')
        ? '*'
        : corsOrigins[0] || '*'
      : corsOrigins.includes(reqOrigin)
        ? reqOrigin
        : corsOrigins[0] || 'null';
  res.setHeader('Access-Control-Allow-Origin', allowOrigin);
  if (allowOrigin !== '*') {
    res.setHeader('Vary', 'Origin');
  }
  res.setHeader('Access-Control-Allow-Methods', 'GET, POST, PATCH, DELETE, OPTIONS');
  res.setHeader(
    'Access-Control-Allow-Headers',
    'Content-Type, Authorization, X-Bridge-Token, X-User-Token',
  );
  res.setHeader('X-Content-Type-Options', 'nosniff');
  res.setHeader('X-Frame-Options', 'DENY');
  res.setHeader('X-XSS-Protection', '1; mode=block');
  res.setHeader('Cache-Control', 'no-store');
  if (req.method === 'OPTIONS') {
    res.writeHead(204);
    res.end();
    return;
  }

  const urlEarly = new URL(req.url ?? '/', `http://${req.headers.host ?? '127.0.0.1'}`);

  if (urlEarly.pathname === '/health' && req.method === 'GET') {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ ok: true, service: 'desk-api' }));
    return;
  }

  // Public APK install — uses desk-api port 8791 (already open on VPS firewall).
  // Over-the-air app updates (public, read-only).
  if (isOtaPath(urlEarly.pathname)) {
    if (handleOtaRoute(req, res, urlEarly)) return;
  }

  if (urlEarly.pathname === '/download/manifest.json' && req.method === 'GET') {
    const manifest = readReleaseManifest();
    const apkPath = resolveApkPath();
    res.writeHead(manifest ? 200 : 404, {
      'Content-Type': 'application/json',
      'Cache-Control': 'no-store',
    });
    res.end(
      JSON.stringify(
        manifest
          ? {
              ok: true,
              ...manifest,
              apkPresent: !!apkPath,
              apkSizeBytes: apkPath ? fs.statSync(apkPath).size : null,
            }
          : { ok: false, error: 'manifest_not_found' },
      ),
    );
    return;
  }

  if (
    (urlEarly.pathname === '/download/bilshenz.apk' ||
      urlEarly.pathname === '/download/bilshenz-release.apk' ||
      urlEarly.pathname.startsWith('/download/bilshenz-v')) &&
    (req.method === 'GET' || req.method === 'HEAD')
  ) {
    let apkPath = resolveApkPath();
    if (urlEarly.pathname.startsWith('/download/bilshenz-v')) {
      const versioned = path.basename(urlEarly.pathname);
      const candidates = [
        path.join(DIST_DIR, versioned),
        path.join('/opt/bilshenz/frontend/dist', versioned),
      ];
      for (const c of candidates) {
        if (fs.existsSync(c)) {
          try {
            apkPath = fs.realpathSync(c);
          } catch {
            apkPath = c;
          }
          break;
        }
      }
    }
    if (!apkPath) {
      res.writeHead(404, { 'Content-Type': 'application/json' });
      res.end(
        JSON.stringify({
          error: 'apk_not_found',
          detail: 'No fresh APK — run deploy/ubuntu/build-apk-on-vps.sh on the VPS.',
        }),
      );
      return;
    }
    serveApkDownload(req, res, apkPath, path.basename(apkPath));
    return;
  }

  if (urlEarly.pathname === '/download' && req.method === 'GET') {
    const apkPath = resolveApkPath();
    const manifest = readReleaseManifest();
    const accept = String(req.headers.accept ?? '');
    if (accept.includes('text/html')) {
      serveInstallHtml(res, apkPath, manifest);
      return;
    }
    res.writeHead(200, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
    res.end(
      JSON.stringify({
        ok: !!apkPath,
        apkUrl: apkPath ? '/download/bilshenz.apk' : null,
        manifestUrl: '/download/manifest.json',
        sizeBytes: apkPath ? fs.statSync(apkPath).size : null,
        versionName: manifest?.versionName ?? null,
        versionCode: manifest?.versionCode ?? null,
        gitCommit: manifest?.gitShort ?? manifest?.gitCommit ?? null,
        buildTime: manifest?.buildTime ?? null,
        sha256: manifest?.sha256 ?? null,
      }),
    );
    return;
  }

  if ((urlEarly.pathname === '/' || urlEarly.pathname === '/install') && req.method === 'GET') {
    const apkPath = resolveApkPath();
    const manifest = readReleaseManifest();
    serveInstallHtml(res, apkPath, manifest);
    return;
  }

  // User auth — public routes (register/login/refresh); /me requires user JWT
  if (isAuthPath(urlEarly.pathname)) {
    if (await handleAuthRoute(req, res, urlEarly)) return;
  }

  // Subscriptions and payments (own auth: user JWT, admin allowlist, signed provider callbacks).
  if (isBillingPath(urlEarly.pathname)) {
    if (await handleBillingRoute(req, res, urlEarly)) return;
  }

  // Binance proxy — owner JWT on the singleton desk; any verified JWT when MULTIUSER_ENABLED.
  if (isBinanceProxyPath(urlEarly.pathname)) {
    const access = await checkBinanceAccess(req, urlEarly);
    if (!access.ok) {
      res.writeHead(401, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ error: 'unauthorized', reason: access.reason }));
      return;
    }
    // Subscription gate on entry routes only; views and closes always pass.
    const subscriptionGate = async (method: string, bridgePath: string, body: Buffer | undefined) =>
      isEntryRoute(method, bridgePath, body) ? checkEntryAllowed(access.userId) : null;
    const personal = usesPersonalWorker(access);
    const preflight = personal
      ? async (method: string, bridgePath: string, body: Buffer | undefined) => {
          if (!access.userId) return { ok: true as const };
          if (method === 'POST' && (bridgePath === '/api/login' || bridgePath === '/api/attach')) {
            let parsed: { api_key?: string; api_secret?: string; testnet?: boolean } = {};
            try {
              parsed = JSON.parse(body?.toString('utf8') || '{}') as typeof parsed;
            } catch {
              return {
                ok: false,
                http: 400,
                payload: { ok: false, error: 'invalid_json' },
              };
            }
            try {
              const w = await connectWorker({
                userId: access.userId,
                apiKey: String(parsed.api_key || ''),
                apiSecret: String(parsed.api_secret || ''),
                testnet: parsed.testnet !== false,
              });
              if (!w.ok || !w.port) {
                const http = w.reason === 'api_key_in_use' ? 409 : w.reason === 'worker_limit' ? 429 : 503;
                return {
                  ok: false,
                  http,
                  payload: { ok: false, error: 'connect_failed', reason: w.reason || 'supervisor_error' },
                };
              }
              return { ok: true as const, baseUrl: workerHttpBase(w.port) };
            } catch (e) {
              const msg = e instanceof Error ? e.message : String(e);
              return {
                ok: false,
                http: 503,
                payload: { ok: false, error: 'supervisor_unreachable', reason: msg },
              };
            }
          }
          try {
            const w = await getWorker(access.userId);
            if (!w?.port) {
              return {
                ok: false,
                http: 409,
                payload: { ok: false, error: 'not_connected', reason: 'connect_binance_first' },
              };
            }
            return { ok: true as const, baseUrl: workerHttpBase(w.port) };
          } catch (e) {
            const msg = e instanceof Error ? e.message : String(e);
            return {
              ok: false,
              http: 503,
              payload: { ok: false, error: 'supervisor_unreachable', reason: msg },
            };
          }
        }
      : undefined;
    const onAfter = personal
      ? async (method: string, bridgePath: string, status: number) => {
          if (access.userId && method === 'POST' && bridgePath === '/api/logout' && status < 500) {
            try {
              await stopWorker(access.userId, true);
            } catch {
              /* worker already gone */
            }
          }
        }
      : undefined;
    try {
      if (await handleBinanceProxy(req, res, urlEarly, subscriptionGate, { preflight, onAfter })) return;
    } catch {
      res.writeHead(502, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ detail: 'Binance bridge unreachable. Ensure Bilshenz-Binance-API is running.' }));
      return;
    }
  }

  if (!authOk(req)) {
    res.writeHead(401, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ error: 'unauthorized' }));
    return;
  }

  try {
    const url = new URL(req.url ?? '/', `http://${req.headers.host ?? '127.0.0.1'}`);

    if (handleValidationRoute(req, res, url)) return;

    if (req.url === '/v1/desk/compute' && req.method === 'POST') {
      const body = await readJson<{
        bundle: MarketBundle;
        prefs?: DeskPrefs;
        journalRows?: unknown[];
        dailyTradeCount?: number;
        nowUtcMs?: number;
        equityRisk?: EquityRiskContext;
      }>(req);
      const cfg = mergeCfg(body.prefs ?? {});
      const raw = computeBilshenzSnapshot({
        bundle: body.bundle,
        cfg,
        dailyTradeCount: body.dailyTradeCount ?? 0,
        journalRows: (body.journalRows as never[]) ?? [],
        nowUtcMs: body.nowUtcMs ?? Date.now(),
        equityRisk: body.equityRisk ?? null,
      });
      const out = sanitizeForClient(raw, body.prefs?.geoRisk);
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify(out));
      return;
    }

    if (req.url === '/v1/desk/execute-gate' && req.method === 'POST') {
      const body = await readJson<{
        bundle: MarketBundle;
        prefs?: DeskPrefs;
        journalRows?: unknown[];
        dailyTradeCount?: number;
        nowUtcMs?: number;
        equityRisk?: EquityRiskContext;
      }>(req);
      const cfg = mergeCfg(body.prefs ?? {});
      const raw = computeBilshenzSnapshot({
        bundle: body.bundle,
        cfg,
        dailyTradeCount: body.dailyTradeCount ?? 0,
        journalRows: (body.journalRows as never[]) ?? [],
        nowUtcMs: body.nowUtcMs ?? Date.now(),
        equityRisk: body.equityRisk ?? null,
      });
      const gate = canExecuteTrade(raw, raw.trade);
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(
        JSON.stringify({
          ok: gate.ok,
          reason: gate.ok ? undefined : publicBlockReason(gate.reason),
        })
      );
      return;
    }

    res.writeHead(404, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ error: 'not_found' }));
  } catch (e) {
    const msg = e instanceof Error ? e.message : String(e);
    res.writeHead(500, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ error: msg }));
  }
});

// Bind 0.0.0.0 so mobile app can reach VPS; Binance bridge stays on 127.0.0.1 or LAN.
attachBinanceWebSocketProxy(
  server,
  (socket) => {
    socket.write('HTTP/1.1 401 Unauthorized\r\n\r\n');
    socket.destroy();
  },
  multiuserEnabled()
    ? async (req, url) => {
        const access = await checkBinanceAccess(req, url);
        if (!usesPersonalWorker(access) || !access.userId) {
          return (process.env.BINANCE_API_URL || 'http://127.0.0.1:8766').replace(/^http/i, 'ws').replace(/\/$/, '');
        }
        const w = await getWorker(access.userId);
        return w?.port ? workerWsBase(w.port) : null;
      }
    : undefined,
);

const isProductionDesk =
  process.env.PRODUCTION_MODE === '1' || process.env.NODE_ENV === 'production';

if (isProductionDesk) {
  if (!API_KEY) {
    console.error('[desk-api] FATAL: DESK_API_KEY required when PRODUCTION_MODE=1');
    process.exit(1);
  }
  if (!process.env.AUTH_JWT_SECRET?.trim() || process.env.AUTH_JWT_SECRET.trim().length < 32) {
    console.error('[desk-api] FATAL: AUTH_JWT_SECRET required (min 32 chars) when PRODUCTION_MODE=1');
    process.exit(1);
  }
}

server.listen(PORT, '0.0.0.0', () => {
  console.log(`[desk-api] listening on http://0.0.0.0:${PORT} (LAN/VPS + localhost)`);
  console.log(`[desk-api] POST /v1/desk/compute · POST /v1/desk/execute-gate · /v1/binance/*`);
  console.log(`[desk-api] /v1/auth/* — user registration, login, JWT sessions`);
  console.log(`[desk-api] POST /v1/validation/event · GET /v1/validation/events · GET /v1/validation/freeze-status`);
  if (isStrategyFreezeEnforced()) console.log('[desk-api] STRATEGY_FREEZE=1 — locked production config');
  if (!API_KEY) console.warn('[desk-api] WARNING: DESK_API_KEY not set — desk routes answer loopback only');
  console.log(`[desk-api] /v1/binance/* auth mode=${binanceAccessMode()} multiuser=${multiuserEnabled() ? 'on' : 'off'}`);
  if (multiuserEnabled()) {
    console.log('[desk-api] MULTIUSER_ENABLED=1 — verified JWTs route to per-trader workers via supervisor');
  } else if (!process.env.BINANCE_OWNER_EMAILS?.trim() && !process.env.BINANCE_OWNER_USER_IDS?.trim()) {
    console.warn('[desk-api] WARNING: BINANCE_OWNER_EMAILS / BINANCE_OWNER_USER_IDS empty — no user can reach the bridge');
  }
  if (!process.env.AUTH_JWT_SECRET?.trim()) {
    console.warn('[desk-api] WARNING: AUTH_JWT_SECRET not set — dev-only JWT signing active');
  }
  void startBilling();
});

/** Subscriptions: migrate, register the payment provider, run the background jobs. */
async function startBilling(): Promise<void> {
  if (!billingConfigured()) {
    console.warn(
      `[desk-api] billing off (DATABASE_URL not set)${subscriptionsEnforced() ? ' — SUBSCRIPTIONS_ENFORCED=1 blocks all new entries' : ''}`,
    );
  } else {
    try {
      const applied = await migrate();
      initProvidersFromEnv();
      console.log(`[desk-api] billing on — migrations applied: ${applied.join(', ') || 'none'}; provider=${process.env.PAYMENTS_PROVIDER || 'sandbox'}`);
      const jobs = async () => {
        try {
          await reconcilePending();
          await expireDue();
          await queueExpiryNotices();
        } catch (e) {
          console.error('[billing] jobs', e instanceof Error ? e.message : e);
        }
      };
      void jobs();
      setInterval(jobs, 60_000).unref();
    } catch (e) {
      console.error('[desk-api] billing start failed:', e instanceof Error ? e.message : e);
    }
  }
  console.log(`[desk-api] subscriptions enforced=${subscriptionsEnforced() ? 'yes' : 'no'}`);
  new EntitlementWatcher(process.env.BINANCE_API_URL || 'http://127.0.0.1:8766', process.env.BRIDGE_TOKEN?.trim() ?? '').start();
}
