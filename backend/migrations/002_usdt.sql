-- USDT payments (docs/multi-user/03-SUBSCRIPTIONS.md, "Paying with USDT").
-- USDT amounts are stored in micro-USDT (6 decimals, the unit TRC20 USDT uses): 40 USDT = 40000000.
-- UGX stays in whole shillings. Prices are fixed per currency and set by admins: no live FX conversion.

CREATE TABLE plan_prices (
  plan_id      text NOT NULL REFERENCES plans(id),
  currency     text NOT NULL CHECK (currency ~ '^[A-Z]{3,5}$'),
  price_amount bigint NOT NULL CHECK (price_amount > 0),   -- in the currency's minor unit (see currency_decimals)
  active       boolean NOT NULL DEFAULT true,
  updated_at   timestamptz NOT NULL DEFAULT now(),
  updated_by   text,
  PRIMARY KEY (plan_id, currency)
);

-- Placeholder USDT prices (about UGX 3,700 per USDT, rounded). Admins must confirm or change them before launch.
INSERT INTO plan_prices (plan_id, currency, price_amount) VALUES
  ('monthly',   'USDT', 40000000),
  ('quarterly', 'USDT', 108000000),
  ('annual',    'USDT', 405000000);

CREATE FUNCTION currency_decimals(c text) RETURNS integer LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE c WHEN 'USDT' THEN 6 ELSE 0 END
$$;

ALTER TABLE payments DROP CONSTRAINT payments_network_check;
ALTER TABLE payments ADD CONSTRAINT payments_network_check
  CHECK (network IN ('mtn', 'airtel', 'usdt_trc20', 'usdt_bep20', 'binance_pay'));
ALTER TABLE payments ALTER COLUMN msisdn_masked DROP NOT NULL;
ALTER TABLE payments ADD CONSTRAINT payments_msisdn_for_mobile_money
  CHECK (network NOT IN ('mtn', 'airtel') OR msisdn_masked IS NOT NULL);

ALTER TABLE payments
  ADD COLUMN pay_to          text,          -- deposit address or Binance Pay checkout link from the provider
  ADD COLUMN pay_expires_at  timestamptz,   -- quote validity shown to the user
  ADD COLUMN tx_hash         text,          -- on-chain transaction / Binance Pay transaction id, as the provider reports it
  ADD COLUMN amount_received bigint,        -- what the provider says arrived (can exceed amount on-chain)
  ADD COLUMN confirmations   integer;

-- One blockchain transfer can fund at most one payment.
CREATE UNIQUE INDEX payments_tx_hash_uniq ON payments (network, lower(tx_hash)) WHERE tx_hash IS NOT NULL;
