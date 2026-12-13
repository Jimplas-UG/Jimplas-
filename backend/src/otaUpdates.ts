/**
 * Self-hosted Expo Updates (expo-updates protocol 0/1) for the Bilshenz app.
 *   GET /v1/updates/manifest   (headers: expo-platform, expo-runtime-version, expo-protocol-version)
 *   GET /v1/updates/assets?rv=&u=&f=
 * Updates live in OTA_DIR/<runtimeVersion>/<unix-ms>/ as produced by deploy/contabo/publish-update.sh
 * (`expo export` output + expoConfig.json). The newest folder wins; rolling back = delete the newest folder.
 * Read-only and public on purpose: it serves the same JS that is inside the APK anyway.
 */
import { createHash } from 'node:crypto';
import * as fs from 'node:fs';
import * as path from 'node:path';
import type { IncomingMessage, ServerResponse } from 'node:http';

const OTA_DIR = process.env.OTA_DIR || '/var/lib/bilshenz/ota';
const SAFE = /^[A-Za-z0-9._-]{1,64}$/;

const MIME: Record<string, string> = {
  png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', gif: 'image/gif', webp: 'image/webp',
  svg: 'image/svg+xml', ttf: 'font/ttf', otf: 'font/otf', woff: 'font/woff', woff2: 'font/woff2',
  json: 'application/json', mp3: 'audio/mpeg', wav: 'audio/wav', mp4: 'video/mp4', bundle: 'application/javascript',
  js: 'application/javascript', hbc: 'application/javascript',
};

export function isOtaPath(p: string): boolean {
  return p === '/v1/updates/manifest' || p === '/v1/updates/assets';
}

interface Meta {
  fileMetadata: Record<string, { bundle: string; assets: { path: string; ext: string }[] }>;
}

function latestUpdateDir(runtimeVersion: string): { dir: string; stamp: string } | null {
  if (!SAFE.test(runtimeVersion)) return null;
  const base = path.join(OTA_DIR, runtimeVersion);
  let entries: string[];
  try {
    entries = fs.readdirSync(base).filter((d) => /^\d{10,16}$/.test(d) && fs.existsSync(path.join(base, d, 'metadata.json')));
  } catch {
    return null;
  }
  if (!entries.length) return null;
  entries.sort((a, b) => Number(b) - Number(a));
  return { dir: path.join(base, entries[0]), stamp: entries[0] };
}

function b64url(buf: Buffer): string {
  return buf.toString('base64').replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function hashToUuid(hex: string): string {
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20, 32)}`;
}

const manifestCache = new Map<string, { manifest: Record<string, unknown>; id: string }>();

function buildManifest(runtimeVersion: string, platform: string, upd: { dir: string; stamp: string }, publicUrl: string) {
  const cacheKey = `${upd.dir}|${platform}|${publicUrl}`;
  const hit = manifestCache.get(cacheKey);
  if (hit) return hit;
  const metaRaw = fs.readFileSync(path.join(upd.dir, 'metadata.json'));
  const meta = JSON.parse(metaRaw.toString('utf8')) as Meta;
  const pm = meta.fileMetadata?.[platform];
  if (!pm) throw new Error(`no ${platform} files in update`);
  let expoClient: Record<string, unknown> = {};
  try {
    expoClient = JSON.parse(fs.readFileSync(path.join(upd.dir, 'expoConfig.json'), 'utf8'));
  } catch {
    /* optional */
  }
  const asset = (rel: string, ext: string | null, launch: boolean) => {
    const data = fs.readFileSync(path.join(upd.dir, rel));
    const e = launch ? 'bundle' : String(ext || '').replace(/^\./, '');
    const q = new URLSearchParams({ rv: runtimeVersion, u: upd.stamp, f: rel });
    return {
      hash: b64url(createHash('sha256').update(data).digest()),
      key: createHash('md5').update(data).digest('hex'),
      fileExtension: `.${e}`,
      contentType: launch ? 'application/javascript' : MIME[e] || 'application/octet-stream',
      url: `${publicUrl}/v1/updates/assets?${q.toString()}`,
    };
  };
  const id = hashToUuid(createHash('sha256').update(metaRaw).digest('hex'));
  const manifest = {
    id,
    createdAt: new Date(Number(upd.stamp)).toISOString(),
    runtimeVersion,
    launchAsset: asset(pm.bundle, null, true),
    assets: pm.assets.map((a) => asset(a.path, a.ext, false)),
    metadata: {},
    extra: { expoClient },
  };
  const out = { manifest, id };
  manifestCache.set(cacheKey, out);
  return out;
}

function multipart(res: ServerResponse, protocol: number, parts: { name: string; body: string }[]) {
  const boundary = `bilshenz-${createHash('md5').update(String(Date.now() + Math.random())).digest('hex')}`;
  const chunks = parts.map(
    (p) =>
      `--${boundary}\r\nContent-Type: application/json; charset=utf-8\r\n` +
      `Content-Disposition: form-data; name="${p.name}"\r\n\r\n${p.body}\r\n`,
  );
  const body = `${chunks.join('')}--${boundary}--\r\n`;
  res.writeHead(200, {
    'expo-protocol-version': String(protocol),
    'expo-sfv-version': '0',
    'cache-control': 'private, max-age=0',
    'content-type': `multipart/mixed; boundary=${boundary}`,
  });
  res.end(body);
}

function publicBase(req: IncomingMessage): string {
  const env = (process.env.PUBLIC_URL || '').trim().replace(/\/$/, '');
  if (env) return env;
  return `https://${String(req.headers.host || '127.0.0.1')}`;
}

export function handleOtaRoute(req: IncomingMessage, res: ServerResponse, url: URL): boolean {
  if (!isOtaPath(url.pathname)) return false;
  if (req.method !== 'GET' && req.method !== 'HEAD') {
    res.writeHead(405);
    res.end();
    return true;
  }
  if (url.pathname === '/v1/updates/assets') {
    const rv = url.searchParams.get('rv') || '';
    const stamp = url.searchParams.get('u') || '';
    const rel = url.searchParams.get('f') || '';
    if (!SAFE.test(rv) || !/^\d{10,16}$/.test(stamp) || !rel || rel.includes('..') || path.isAbsolute(rel)) {
      res.writeHead(400);
      res.end('bad_asset');
      return true;
    }
    const root = path.join(OTA_DIR, rv, stamp);
    const file = path.resolve(root, rel);
    if (!file.startsWith(path.resolve(root) + path.sep) || !fs.existsSync(file) || !fs.statSync(file).isFile()) {
      res.writeHead(404);
      res.end('not_found');
      return true;
    }
    const ext = path.extname(file).slice(1).toLowerCase();
    res.writeHead(200, {
      'content-type': rel.startsWith('_expo/static/js/') ? 'application/javascript' : MIME[ext] || 'application/octet-stream',
      'cache-control': 'public, max-age=31536000, immutable',
      'content-length': fs.statSync(file).size,
    });
    if (req.method === 'HEAD') res.end();
    else fs.createReadStream(file).pipe(res);
    return true;
  }

  const protocol = Number(req.headers['expo-protocol-version'] ?? 0) === 1 ? 1 : 0;
  const platform = String(req.headers['expo-platform'] ?? url.searchParams.get('platform') ?? '');
  const runtimeVersion = String(req.headers['expo-runtime-version'] ?? url.searchParams.get('runtime-version') ?? '');
  if (platform !== 'android' && platform !== 'ios') {
    res.writeHead(400, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ error: 'unsupported_platform' }));
    return true;
  }
  const upd = latestUpdateDir(runtimeVersion);
  const noUpdate = () => {
    if (protocol === 1) {
      multipart(res, 1, [{ name: 'directive', body: JSON.stringify({ type: 'noUpdateAvailable' }) }]);
    } else {
      res.writeHead(404, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ error: 'no_update_for_runtime', runtimeVersion }));
    }
  };
  if (!upd) {
    noUpdate();
    return true;
  }
  try {
    const { manifest, id } = buildManifest(runtimeVersion, platform, upd, publicBase(req));
    if (protocol === 1 && String(req.headers['expo-current-update-id'] ?? '') === id) {
      noUpdate();
      return true;
    }
    multipart(res, protocol, [
      { name: 'manifest', body: JSON.stringify(manifest) },
      { name: 'extensions', body: JSON.stringify({ assetRequestHeaders: {} }) },
    ]);
  } catch (e) {
    console.error('[ota] manifest error', e instanceof Error ? e.message : e);
    res.writeHead(500, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ error: 'manifest_error' }));
  }
  return true;
}
