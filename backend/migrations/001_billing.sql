-- Subscriptions and payments (docs/multi-user/03-SUBSCRIPTIONS.md).
-- Money is stored as whole UGX (the shilling has no minor unit in practice). Users still live in the
-- JSON auth store until Phase 1 moves them here, so user_id is the auth store's UUID as text.

CREATE TABLE plans (
  id              text PRIMARY KEY CHECK (id ~ '^[a-z0-9_]{2,32}$'),
  name            text NOT NULL,
  duration_months integer NOT NULL CHECK (duration_months > 0 AND duration_months <= 36),
  price_amount    bigint NOT NULL CHECK (price_amount > 0),
  currency        text NOT NULL DEFAULT 'UGX' CHECK (currency ~ '^[A-Z]{3}$'),
  active          boolean NOT NULL DEFAULT true,
  sort_order      integer NOT NULL DEFAULT 0,
  updated_at      timestamptz NOT NULL DEFAULT now(),
  updated_by      text
);

INSERT INTO plans (id, name, duration_months, price_amount, currency, sort_order) VALUES
  ('monthly',   'Monthly',   1,  150000,  'UGX', 1),
  ('quarterly', 'Quarterly', 3,  400000,  'UGX', 2),
  ('annual',    'Annual',    12, 1500000, 'UGX', 3);

CREATE TABLE payments (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id          text NOT NULL,
  plan_id          text NOT NULL REFERENCES plans(id),
  amount           bigint NOT NULL CHECK (amount > 0),
  currency         text NOT NULL,
  provider         text NOT NULL,
  network          text NOT NULL CHECK (network IN ('mtn', 'airtel')),
  msisdn_masked    text NOT NULL,
  reference        text NOT NULL UNIQUE,          -- our merchant reference sent to the provider
  provider_tx_id   text,
  status           text NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending', 'succeeded', 'failed', 'reversed', 'expired')),
  failure_reason   text,
  idempotency_key  text NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  succeeded_at     timestamptz,
  UNIQUE (user_id, idempotency_key),
  UNIQUE (provider, provider_tx_id)
);
CREATE INDEX payments_user_idx ON payments (user_id, created_at DESC);
CREATE INDEX payments_pending_idx ON payments (status, created_at) WHERE status = 'pending';

-- One membership row per user; its periods are the renewal history.
CREATE TABLE subscriptions (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id           text NOT NULL UNIQUE,
  plan_id           text NOT NULL REFERENCES plans(id),
  amount            bigint NOT NULL,
  currency          text NOT NULL,
  status            text NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'active', 'expired', 'suspended', 'cancelled')),
  starts_at         timestamptz,
  expires_at        timestamptz,
  payment_reference text,
  suspended_at      timestamptz,
  suspended_reason  text,
  cancelled_at      timestamptz,
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX subscriptions_expiry_idx ON subscriptions (status, expires_at);

CREATE TABLE subscription_periods (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  subscription_id uuid NOT NULL REFERENCES subscriptions(id),
  kind            text NOT NULL CHECK (kind IN ('purchase', 'renewal', 'admin_extension')),
  plan_id         text REFERENCES plans(id),
  starts_at       timestamptz NOT NULL,
  ends_at         timestamptz NOT NULL CHECK (ends_at > starts_at),
  payment_id      uuid UNIQUE REFERENCES payments(id),   -- one payment funds at most one period
  amount          bigint NOT NULL DEFAULT 0,
  currency        text NOT NULL DEFAULT 'UGX',
  reason          text,
  created_by      text NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  reversed_at     timestamptz
);
CREATE INDEX periods_sub_idx ON subscription_periods (subscription_id, ends_at);

-- Every provider callback, verified or not. A provider event is processed once.
CREATE TABLE payment_events (
  id                bigserial PRIMARY KEY,
  provider          text NOT NULL,
  provider_event_id text NOT NULL,
  reference         text,
  signature_ok      boolean NOT NULL,
  outcome           text NOT NULL,
  received_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (provider, provider_event_id)
);

CREATE TABLE refunds (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  payment_id   uuid NOT NULL REFERENCES payments(id),
  kind         text NOT NULL CHECK (kind IN ('refund', 'reversal')),
  amount       bigint NOT NULL CHECK (amount > 0),
  currency     text NOT NULL,
  reason       text NOT NULL,
  provider_ref text,
  created_by   text NOT NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  UNIQUE (payment_id, kind)
);

CREATE TABLE notices (
  id              bigserial PRIMARY KEY,
  user_id         text NOT NULL,
  kind            text NOT NULL,          -- expires_7d, expires_1d, expired
  subscription_id uuid NOT NULL REFERENCES subscriptions(id),
  period_end      timestamptz NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  sent_at         timestamptz,
  UNIQUE (subscription_id, kind, period_end)
);

CREATE TABLE audit_log (
  id             bigserial PRIMARY KEY,
  ts             timestamptz NOT NULL DEFAULT now(),
  actor          text NOT NULL,           -- user id, 'system' or 'provider:<name>'
  actor_role     text NOT NULL,           -- user, admin, system, provider
  action         text NOT NULL,
  target_user_id text,
  detail         jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX audit_ts_idx ON audit_log (ts DESC);

-- The audit log is append-only.
CREATE FUNCTION audit_log_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'audit_log is append-only';
END $$;
CREATE TRIGGER audit_log_no_update BEFORE UPDATE OR DELETE ON audit_log
  FOR EACH ROW EXECUTE FUNCTION audit_log_immutable();
