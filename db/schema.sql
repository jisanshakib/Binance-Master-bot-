-- Binance Events Telegram Bot — Supabase PostgreSQL Schema
-- Requires a DIRECT Postgres connection (port 5432, sslmode=require).

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- 1. Telegram Users
CREATE TABLE IF NOT EXISTS users (
    id bigint PRIMARY KEY,
    username text,
    language text CHECK (language IS NULL OR language IN ('bn', 'en')),
    notifications_on boolean NOT NULL DEFAULT true,
    is_blocked boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now()
);

-- 2. Admins (Owner + Owner-appointed Admins)
CREATE TABLE IF NOT EXISTS admins (
    user_id bigint PRIMARY KEY,
    username text,
    role text NOT NULL CHECK (role IN ('owner', 'admin')),
    appointed_by bigint,
    appointed_at timestamptz NOT NULL DEFAULT now()
);

-- 3. Categories (extensible in DB; shipped bot seeds exactly 3)
CREATE TABLE IF NOT EXISTS categories (
    id serial PRIMARY KEY,
    key text NOT NULL UNIQUE,
    name_bn text NOT NULL,
    name_en text NOT NULL,
    sort_order int NOT NULL DEFAULT 0
);

-- 4. Sub-categories (extensible in DB; shipped bot seeds exact tree)
CREATE TABLE IF NOT EXISTS subcategories (
    id serial PRIMARY KEY,
    category_id int NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
    key text NOT NULL UNIQUE,
    name_bn text NOT NULL,
    name_en text NOT NULL,
    sort_order int NOT NULL DEFAULT 0
);

-- 5. Events
CREATE TABLE IF NOT EXISTS events (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source text NOT NULL,
    source_event_id text NOT NULL,
    subcategory_id int NOT NULL REFERENCES subcategories(id),
    event_type text NOT NULL CHECK (
        event_type IN ('spot_tournament', 'alpha_trading', 'alpha_points', 'defi', 'booster')
    ),
    status text NOT NULL CHECK (
        status IN ('upcoming', 'running', 'ended', 'hidden', 'deleted')
    ),
    is_hidden boolean NOT NULL DEFAULT false,
    is_manual boolean NOT NULL DEFAULT false,
    start_at timestamptz NOT NULL,
    end_at timestamptz NOT NULL,
    prize_pool_text text NOT NULL,
    prize_pool_amount numeric,
    prize_token text,
    official_url text NOT NULL,
    source_hash text NOT NULL,
    locked_fields jsonb NOT NULL DEFAULT '[]'::jsonb,
    needs_review boolean NOT NULL DEFAULT false,
    review_reason text,
    notify_on_change boolean NOT NULL DEFAULT false,
    leaderboard_url text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, source_event_id)
);

-- 6. Event Details (per language: 'bn' and 'en')
CREATE TABLE IF NOT EXISTS event_details (
    event_id uuid NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    language text NOT NULL CHECK (language IN ('bn', 'en')),
    title text NOT NULL,
    short_title text NOT NULL,
    how_to_join text NOT NULL,
    reward_text text NOT NULL DEFAULT '',
    rank_table_json jsonb NOT NULL DEFAULT '[]'::jsonb,
    extra_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (event_id, language)
);

-- 7. Leaderboard Snapshots (Spot Tournaments and leaderboard-enabled events)
CREATE TABLE IF NOT EXISTS leaderboard_snapshots (
    id bigserial PRIMARY KEY,
    event_id uuid NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    snapshot_hash text NOT NULL,
    top_10_json jsonb NOT NULL DEFAULT '[]'::jsonb,
    total_participants bigint,
    total_volume numeric,
    fetched_at timestamptz NOT NULL DEFAULT now()
);

-- 8. DeFi Vaults Metadata (required before showing on-chain participant count)
CREATE TABLE IF NOT EXISTS defi_vaults (
    event_id uuid PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
    chain_id int NOT NULL,
    receipt_token text NOT NULL,
    receipt_decimals int NOT NULL,
    deposit_token text NOT NULL,
    min_deposit numeric NOT NULL,
    start_block bigint NOT NULL,
    last_scanned_block bigint NOT NULL DEFAULT 0,
    prize_pool_usd numeric,
    share_rule text NOT NULL DEFAULT 'equal'
);

-- 9. DeFi On-Chain Mint Events (ERC-20 Transfer from 0x0)
CREATE TABLE IF NOT EXISTS defi_mints (
    event_id uuid NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    tx_hash text NOT NULL,
    log_index int NOT NULL,
    block_number bigint NOT NULL,
    recipient text NOT NULL,
    amount_raw numeric NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (event_id, tx_hash, log_index)
);

-- 10. Notifications Log (delivery stats + deduplication across restarts)
CREATE TABLE IF NOT EXISTS notifications_log (
    id bigserial PRIMARY KEY,
    event_id uuid REFERENCES events(id) ON DELETE SET NULL,
    kind text NOT NULL CHECK (kind IN ('new_event', 'leaderboard', 'ending_soon', 'ended')),
    dedupe_key text,
    sent_at timestamptz NOT NULL DEFAULT now(),
    sent_count int NOT NULL DEFAULT 0,
    failed_count int NOT NULL DEFAULT 0
);

-- 11. Admin Audit Log (every admin mutation)
CREATE TABLE IF NOT EXISTS audit_log (
    id bigserial PRIMARY KEY,
    admin_id bigint NOT NULL,
    action text NOT NULL,
    event_id uuid,
    details jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 12. Checker State (persisted in Postgres so restarts resume cleanly)
CREATE TABLE IF NOT EXISTS checker_state (
    checker_name text PRIMARY KEY,
    last_run_at timestamptz,
    last_success_at timestamptz,
    last_error text,
    consecutive_failures int NOT NULL DEFAULT 0
);

-- 13. Admin-Only Error Logs (deduplicated, secret-redacted, retention-managed)
CREATE TABLE IF NOT EXISTS error_logs (
    id bigserial PRIMARY KEY,
    log_id text NOT NULL UNIQUE,
    dedupe_hash text NOT NULL,
    severity text NOT NULL CHECK (severity IN ('INFO', 'WARNING', 'ERROR', 'CRITICAL')),
    component text NOT NULL CHECK (
        component IN (
            'announcements', 'alpha', 'web3', 'leaderboard', 'onchain',
            'notify', 'telegram', 'db', 'admin', 'wizard', 'cache', 'health', 'gemini', 'main'
        )
    ),
    event_id uuid,
    event_name text,
    error_type text NOT NULL,
    error_message text NOT NULL,
    traceback_short text NOT NULL DEFAULT '',
    bot_action text NOT NULL DEFAULT '',
    retry_count int NOT NULL DEFAULT 0,
    occurrence_count int NOT NULL DEFAULT 1,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now()
);

-- 14. Durable Per-User Reply Keyboard Session State (survives restarts)
CREATE TABLE IF NOT EXISTS user_sessions (
    user_id bigint PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    screen text NOT NULL,
    language text CHECK (language IS NULL OR language IN ('bn', 'en')),
    button_map jsonb NOT NULL DEFAULT '{}'::jsonb,
    keyboard_rows jsonb NOT NULL DEFAULT '[]'::jsonb,
    state_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL DEFAULT (now() + interval '24 hours')
);

-- Indexes
CREATE INDEX IF NOT EXISTS idx_events_status_subcat_end
    ON events (status, subcategory_id, end_at);

CREATE INDEX IF NOT EXISTS idx_events_status_hidden_subcat_end
    ON events (status, is_hidden, subcategory_id, end_at);

CREATE INDEX IF NOT EXISTS idx_events_source_id
    ON events (source, source_event_id);

CREATE INDEX IF NOT EXISTS idx_events_official_url
    ON events (official_url);

CREATE INDEX IF NOT EXISTS idx_leaderboard_event_fetched
    ON leaderboard_snapshots (event_id, fetched_at DESC);

CREATE INDEX IF NOT EXISTS idx_leaderboard_event_hash
    ON leaderboard_snapshots (event_id, snapshot_hash);

CREATE INDEX IF NOT EXISTS idx_defi_mints_event_recipient
    ON defi_mints (event_id, recipient);

CREATE INDEX IF NOT EXISTS idx_users_notifications_on
    ON users (notifications_on);

CREATE INDEX IF NOT EXISTS idx_users_username_lower
    ON users (lower(username));

CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_log_unique_dedupe
    ON notifications_log (event_id, kind, dedupe_key)
    WHERE dedupe_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_error_logs_last_seen
    ON error_logs (last_seen_at DESC);

CREATE INDEX IF NOT EXISTS idx_error_logs_severity_last_seen
    ON error_logs (severity, last_seen_at DESC);

CREATE INDEX IF NOT EXISTS idx_error_logs_component_last_seen
    ON error_logs (component, last_seen_at DESC);

CREATE INDEX IF NOT EXISTS idx_error_logs_dedupe_hash
    ON error_logs (dedupe_hash);

CREATE INDEX IF NOT EXISTS idx_user_sessions_expires_at
    ON user_sessions (expires_at);

-- Exact Category & Sub-category Tree (§3)
INSERT INTO categories (key, name_bn, name_en, sort_order) VALUES
    ('binance_internal', 'বাইন্যান্স ইন্টারনাল', 'Binance Internal', 1),
    ('binance_web3',     'বাইন্যান্স ওয়েব৩',    'Binance Web3',     2),
    ('binance_alpha',    'বাইন্যান্স আলফা',     'Binance Alpha',    3)
ON CONFLICT (key) DO UPDATE
SET name_bn = EXCLUDED.name_bn,
    name_en = EXCLUDED.name_en,
    sort_order = EXCLUDED.sort_order;

INSERT INTO subcategories (category_id, key, name_bn, name_en, sort_order)
SELECT c.id, v.key, v.name_bn, v.name_en, v.sort_order
FROM (VALUES
    ('binance_internal', 'spot_trading_tournament',   'স্পট ট্রেডিং টুর্নামেন্ট', 'Spot Trading Tournament',   1),
    ('binance_web3',     'defi_event',                'DeFi ইভেন্ট',             'DeFi Event',                1),
    ('binance_web3',     'booster_campaign',          'বুস্টার ক্যাম্পেইন',       'Booster Campaign',          2),
    ('binance_alpha',    'alpha_points_events',       'আলফা পয়েন্টস ইভেন্ট',     'Alpha Points Events',       1),
    ('binance_alpha',    'alpha_trading_competition', 'আলফা ট্রেডিং কম্পিটিশন',  'Alpha Trading Competition', 2)
) AS v(cat_key, key, name_bn, name_en, sort_order)
JOIN categories c ON c.key = v.cat_key
ON CONFLICT (key) DO UPDATE
SET category_id = EXCLUDED.category_id,
    name_bn = EXCLUDED.name_bn,
    name_en = EXCLUDED.name_en,
    sort_order = EXCLUDED.sort_order;
