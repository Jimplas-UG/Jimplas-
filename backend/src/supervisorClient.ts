/**
 * Desk-api client for the loopback multi-user supervisor (Python, :8770).
 * Never expose this to the public internet; workers bind 127.0.0.1.
 */

export function multiuserEnabled(): boolean {
  const raw = (process.env.MULTIUSER_ENABLED ?? '1').trim().toLowerCase();
  return raw !== '0' && raw !== 'false' && raw !== 'off' && raw !== 'no';
}

export function supervisorBase(): string {
  return (process.env.SUPERVISOR_URL || 'http://127.0.0.1:8770').replace(/\/$/, '');
}

function supervisorToken(): string {
  return (process.env.SUPERVISOR_TOKEN || process.env.BRIDGE_TOKEN || '').trim();
}

export interface WorkerRecord {
  ok: boolean;
  user_id?: string;
  port?: number;
  status?: string;
  last4?: string;
  testnet?: boolean;
  pid?: number;
  reused?: boolean;
  reason?: string;
  error?: string;
}

async function supervisorFetch(path: string, init: RequestInit = {}, timeoutMs = 45_000): Promise<{
  status: number;
  body: WorkerRecord & { workers?: WorkerRecord[]; detail?: unknown };
}> {
  const headers: Record<string, string> = { ...(init.headers as Record<string, string> | undefined) };
  const tok = supervisorToken();
  if (tok) headers['X-Supervisor-Token'] = tok;
  const upstream = await fetch(`${supervisorBase()}${path}`, {
    ...init,
    headers,
    signal: AbortSignal.timeout(timeoutMs),
  });
  const body = (await upstream.json().catch(() => ({}))) as WorkerRecord & {
    workers?: WorkerRecord[];
    detail?: unknown;
  };
  return { status: upstream.status, body };
}

function reasonFrom(body: WorkerRecord & { detail?: unknown }): string {
  if (typeof body.reason === 'string' && body.reason) return body.reason;
  const d = body.detail;
  if (typeof d === 'string') return d;
  if (d && typeof d === 'object' && 'reason' in d && typeof (d as { reason: unknown }).reason === 'string') {
    return (d as { reason: string }).reason;
  }
  return body.error || 'supervisor_error';
}

export async function connectWorker(input: {
  userId: string;
  apiKey: string;
  apiSecret: string;
  testnet: boolean;
}): Promise<WorkerRecord> {
  const { status, body } = await supervisorFetch(
    '/v1/workers/connect',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        user_id: input.userId,
        api_key: input.apiKey,
        api_secret: input.apiSecret,
        testnet: input.testnet,
      }),
    },
    60_000,
  );
  if (status >= 400 || body.ok === false) {
    return { ok: false, reason: reasonFrom(body) };
  }
  return { ...body, ok: true };
}

export async function getWorker(userId: string): Promise<WorkerRecord | null> {
  const { status, body } = await supervisorFetch(`/v1/workers/${encodeURIComponent(userId)}`, {
    method: 'GET',
  });
  if (status === 404) return null;
  if (status >= 400 || !body.port) return null;
  return { ...body, ok: true };
}

export async function stopWorker(userId: string, clearKeys = true): Promise<void> {
  const q = clearKeys ? '?clear=1' : '';
  await supervisorFetch(`/v1/workers/${encodeURIComponent(userId)}${q}`, { method: 'DELETE' });
}

export function workerHttpBase(port: number): string {
  return `http://127.0.0.1:${port}`;
}

export function workerWsBase(port: number): string {
  return `ws://127.0.0.1:${port}`;
}
