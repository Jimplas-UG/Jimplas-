/**
 * PostgreSQL access for billing. DATABASE_URL, e.g. postgres://bsv3@127.0.0.1:5432/bsv3
 * Migrations: backend/migrations/NNN_*.sql, applied once each, in order, under an advisory lock.
 */
import * as fs from 'node:fs';
import * as path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

export type Queryable = Pick<pg.PoolClient, 'query'>;

const MIGRATIONS_DIR = path.join(path.dirname(fileURLToPath(import.meta.url)), '../../migrations');
const MIGRATION_LOCK = 724_001;

let pool: pg.Pool | null = null;

export function billingConfigured(): boolean {
  return !!(process.env.DATABASE_URL ?? '').trim();
}

export function getPool(): pg.Pool {
  if (!pool) {
    const url = (process.env.DATABASE_URL ?? '').trim();
    if (!url) throw new Error('DATABASE_URL not set');
    pool = new pg.Pool({ connectionString: url, max: Number(process.env.DATABASE_POOL_MAX) || 10 });
    pool.on('error', (e) => console.error('[billing] pg pool error', e.message));
  }
  return pool;
}

export async function closePool(): Promise<void> {
  if (pool) {
    const p = pool;
    pool = null;
    await p.end();
  }
}

export async function query<T extends pg.QueryResultRow = pg.QueryResultRow>(
  sql: string,
  params: unknown[] = [],
  client?: Queryable,
): Promise<T[]> {
  const res = await (client ?? getPool()).query<T>(sql, params);
  return res.rows;
}

/** Run fn in one transaction; rolls back on throw. */
export async function tx<T>(fn: (c: pg.PoolClient) => Promise<T>): Promise<T> {
  const c = await getPool().connect();
  try {
    await c.query('BEGIN');
    const out = await fn(c);
    await c.query('COMMIT');
    return out;
  } catch (e) {
    try {
      await c.query('ROLLBACK');
    } catch {
      /* connection already broken */
    }
    throw e;
  } finally {
    c.release();
  }
}

export async function migrate(): Promise<string[]> {
  const files = fs
    .readdirSync(MIGRATIONS_DIR)
    .filter((f) => /^\d{3}_[a-z0-9_]+\.sql$/.test(f))
    .sort();
  const c = await getPool().connect();
  const applied: string[] = [];
  try {
    await c.query('SELECT pg_advisory_lock($1)', [MIGRATION_LOCK]);
    await c.query(
      'CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())',
    );
    const done = new Set((await c.query<{ name: string }>('SELECT name FROM schema_migrations')).rows.map((r) => r.name));
    for (const f of files) {
      if (done.has(f)) continue;
      const sql = fs.readFileSync(path.join(MIGRATIONS_DIR, f), 'utf8');
      await c.query('BEGIN');
      try {
        await c.query(sql);
        await c.query('INSERT INTO schema_migrations (name) VALUES ($1)', [f]);
        await c.query('COMMIT');
        applied.push(f);
      } catch (e) {
        await c.query('ROLLBACK');
        throw new Error(`migration ${f} failed: ${e instanceof Error ? e.message : String(e)}`);
      }
    }
  } finally {
    try {
      await c.query('SELECT pg_advisory_unlock($1)', [MIGRATION_LOCK]);
    } finally {
      c.release();
    }
  }
  return applied;
}

export async function audit(
  c: Queryable | undefined,
  actor: string,
  actorRole: 'user' | 'admin' | 'system' | 'provider',
  action: string,
  targetUserId: string | null,
  detail: Record<string, unknown> = {},
): Promise<void> {
  await query(
    'INSERT INTO audit_log (actor, actor_role, action, target_user_id, detail) VALUES ($1, $2, $3, $4, $5)',
    [actor, actorRole, action, targetUserId, JSON.stringify(detail)],
    c,
  );
}
