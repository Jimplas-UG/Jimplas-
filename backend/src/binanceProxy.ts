/**
 * Proxy Binance Python bridge through desk-api (:8791) so mobile carriers
 * reach Binance via the same URL as strategy API.
 */
import type { IncomingMessage, ServerResponse } from 'node:http';

const BINANCE_BASE = (process.env.BINANCE_API_URL || 'http://127.0.0.1:8766').replace(/\/$/, '');
const PREFIX = '/v1/binance';

export function defaultBinanceBase(): string {
  return BINANCE_BASE;
}

export function isBinanceProxyPath(pathname: string): boolean {
  return pathname === PREFIX || pathname.startsWith(`${PREFIX}/`);
}

function binanceTargetUrl(pathname: string, search: string, baseUrl?: string): string {
  const rest = pathname.slice(PREFIX.length) || '/';
  const base = (baseUrl || BINANCE_BASE).replace(/\/$/, '');
  return `${base}${rest}${search}`;
}

function copyResponseHeaders(from: Response, res: ServerResponse) {
  const ct = from.headers.get('content-type');
  if (ct) res.setHeader('Content-Type', ct);
}

/** Optional access gate run after the body is read (subscription enforcement on entry routes). */
export type ProxyGate = (
  method: string,
  bridgePath: string,
  body: Buffer | undefined,
) => Promise<{ ok: boolean; http?: number; reason?: string } | null>;

export type ProxyPreflight = (
  method: string,
  bridgePath: string,
  body: Buffer | undefined,
) => Promise<{
  ok: boolean;
  http?: number;
  payload?: unknown;
  baseUrl?: string;
} | null>;

export async function handleBinanceProxy(
  req: IncomingMessage,
  res: ServerResponse,
  url: URL,
  gate?: ProxyGate,
  opts?: { baseUrl?: string; preflight?: ProxyPreflight; onAfter?: (method: string, path: string, status: number) => Promise<void> },
): Promise<boolean> {
  if (!isBinanceProxyPath(url.pathname)) return false;

  const method = req.method ?? 'GET';
  const headers: Record<string, string> = {};
  if (req.headers['content-type']) headers['Content-Type'] = String(req.headers['content-type']);
  const bridgeToken = process.env.BRIDGE_TOKEN?.trim();
  if (bridgeToken) headers['X-Bridge-Token'] = bridgeToken;

  let body: Buffer | undefined;
  if (method !== 'GET' && method !== 'HEAD') {
    body = await new Promise<Buffer>((resolve, reject) => {
      const chunks: Buffer[] = [];
      req.on('data', (c) => chunks.push(c));
      req.on('end', () => resolve(Buffer.concat(chunks)));
      req.on('error', reject);
    });
  }

  const bridgePath = url.pathname.slice(PREFIX.length) || '/';
  let baseUrl = opts?.baseUrl;

  if (opts?.preflight) {
    const pre = await opts.preflight(method, bridgePath, body);
    if (pre && !pre.ok) {
      res.writeHead(pre.http ?? 409, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify(pre.payload ?? { error: 'not_connected' }));
      return true;
    }
    if (pre?.baseUrl) baseUrl = pre.baseUrl;
  }

  if (gate) {
    const verdict = await gate(method, bridgePath, body);
    if (verdict && !verdict.ok) {
      res.writeHead(verdict.http ?? 402, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ error: 'trading_not_allowed', reason: verdict.reason }));
      return true;
    }
  }

  const target = binanceTargetUrl(url.pathname, url.search, baseUrl);
  try {
    const timeoutMs = target.includes('/health') ? 8_000 : 45_000;
    const upstream = await fetch(target, {
      method,
      headers,
      body: body?.length ? new Uint8Array(body) : undefined,
      signal: AbortSignal.timeout(timeoutMs),
    });
    const text = await upstream.text();
    copyResponseHeaders(upstream, res);
    res.writeHead(upstream.status, { 'Content-Type': upstream.headers.get('content-type') || 'application/json' });
    res.end(text);
    if (opts?.onAfter) await opts.onAfter(method, bridgePath, upstream.status);
  } catch (e) {
    const msg = e instanceof Error ? e.message : String(e);
    res.writeHead(502, { 'Content-Type': 'application/json' });
    res.end(
      JSON.stringify({
        detail: `Binance bridge unreachable (${msg}). Ensure Bilshenz-Binance-API is running on ${baseUrl || BINANCE_BASE}.`,
      }),
    );
  }
  return true;
}
