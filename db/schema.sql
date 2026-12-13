-- ============================================================================
-- Binance Events Telegram Bot — ONE Complete Database SQL File (db/schema.sql)
-- ============================================================================
-- Schema Version : 1.6.0
-- Last Updated   : 2026-12-13
--
-- WHAT THIS FILE IS (Simple Guide):
--   This is the ONLY SQL file you need for the bot's Supabase PostgreSQL database.
--   All tables, columns, check constraints (including 'gemini' in error_logs),
--   unique constraints, indexes, and the 3-category tree live right here.
--   You do NOT need to run any separate migration SQL files.
--
-- HOW TO RUN:
--   1. Open Supabase Dashboard -> SQL Editor -> New query.
--   2. Copy and paste this ENTIRE file and click "Run".
--
-- SAFE TO RE-RUN ANYTIME (NO DATA LOSS):
--   - Works on a brand-new empty database AND on an existing live database.
--   - Running this file twice (or after future bot updates) causes NO error
--     and NEVER deletes any users, admins, events, leaderboards, or logs.
--   - Contains ZERO DROP TABLE, ZERO TRUNCATE, and ZERO DELETE statements.
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ============================================================================
-- SECTION 1: TABLES (Fresh setup — skipped safely if table already exists)
-- ============================================================================

-- 1. Telegram Users
CREATE TABLE IF NOT EXISTS public.users (
    id bigint PRIMARY KEY,
    username text,
    language text CHECK (language IS NULL OR language IN ('bn', 'en')),
    notifications_on boolean NOT NULL DEFAULT true,
    is_blocked boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now()
);

-- 2. Admins (Owner + Owner-appointed Admins)
CREATE TABLE IF NOT EXISTS public.admins (
    user_id bigint PRIMARY KEY,
    username text,
    role text NOT NULL CHECK (role IN ('owner', 'admin')),
    appointed_by bigint,
    appointed_at timestamptz NOT NULL DEFAULT now()
);

-- 3. Categories (extensible in DB; shipped bot seeds exactly 3)
CREATE TABLE IF NOT EXISTS public.categories (
    id serial PRIMARY KEY,
    key text NOT NULL UNIQUE,
    name_bn text NOT NULL,
    name_en text NOT NULL,
    sort_order int NOT NULL DEFAULT 0,
    is_visible boolean NOT NULL DEFAULT true
);

-- 4. Sub-categories (extensible in DB; shipped bot seeds exact 5-item tree)
CREATE TABLE IF NOT EXISTS public.subcategories (
    id serial PRIMARY KEY,
    category_id int NOT NULL REFERENCES public.categories(id) ON DELETE CASCADE,
    key text NOT NULL UNIQUE,
    name_bn text NOT NULL,
    name_en text NOT NULL,
    sort_order int NOT NULL DEFAULT 0
);

-- 5. Events (Identity = source + source_event_id)
CREATE TABLE IF NOT EXISTS public.events (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source text NOT NULL,
    source_event_id text NOT NULL,
    subcategory_id int NOT NULL REFERENCES public.subcategories(id),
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
CREATE TABLE IF NOT EXISTS public.event_details (
    event_id uuid NOT NULL REFERENCES public.events(id) ON DELETE CASCADE,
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
CREATE TABLE IF NOT EXISTS public.leaderboard_snapshots (
    id bigserial PRIMARY KEY,
    event_id uuid NOT NULL REFERENCES public.events(id) ON DELETE CASCADE,
    snapshot_hash text NOT NULL,
    top_10_json jsonb NOT NULL DEFAULT '[]'::jsonb,
    total_participants bigint,
    total_volume numeric,
    fetched_at timestamptz NOT NULL DEFAULT now()
);

-- 8. DeFi Vaults Metadata (required before showing on-chain participant count)
CREATE TABLE IF NOT EXISTS public.defi_vaults (
    event_id uuid PRIMARY KEY REFERENCES public.events(id) ON DELETE CASCADE,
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
CREATE TABLE IF NOT EXISTS public.defi_mints (
    event_id uuid NOT NULL REFERENCES public.events(id) ON DELETE CASCADE,
    tx_hash text NOT NULL,
    log_index int NOT NULL,
    block_number bigint NOT NULL,
    recipient text NOT NULL,
    amount_raw numeric NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (event_id, tx_hash, log_index)
);

-- 10. Notifications Log (delivery stats + deduplication across restarts)
CREATE TABLE IF NOT EXISTS public.notifications_log (
    id bigserial PRIMARY KEY,
    event_id uuid REFERENCES public.events(id) ON DELETE SET NULL,
    kind text NOT NULL CHECK (kind IN ('new_event', 'leaderboard', 'ending_soon', 'ended')),
    dedupe_key text,
    sent_at timestamptz NOT NULL DEFAULT now(),
    sent_count int NOT NULL DEFAULT 0,
    failed_count int NOT NULL DEFAULT 0,
    suppressed boolean NOT NULL DEFAULT false,
    suppressed_reason text
);

-- 11. Admin Audit Log (every admin mutation)
CREATE TABLE IF NOT EXISTS public.audit_log (
    id bigserial PRIMARY KEY,
    admin_id bigint NOT NULL,
    action text NOT NULL,
    event_id uuid,
    details jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 12. Checker State (persisted in Postgres so restarts resume cleanly)
CREATE TABLE IF NOT EXISTS public.checker_state (
    checker_name text PRIMARY KEY,
    last_run_at timestamptz,
    last_success_at timestamptz,
    last_error text,
    consecutive_failures int NOT NULL DEFAULT 0
);

-- 13. Admin-Only Error Logs (deduplicated, secret-redacted, retention-managed)
CREATE TABLE IF NOT EXISTS public.error_logs (
    id bigserial PRIMARY KEY,
    log_id text NOT NULL UNIQUE,
    dedupe_hash text NOT NULL,
    severity text NOT NULL CHECK (severity IN ('INFO', 'WARNING', 'ERROR', 'CRITICAL')),
    component text NOT NULL CHECK (
        component IN (
            'announcements', 'alpha', 'web3', 'leaderboard', 'onchain',
            'notify', 'telegram', 'db', 'admin', 'wizard', 'cache',
            'health', 'gemini', 'main'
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
CREATE TABLE IF NOT EXISTS public.user_sessions (
    user_id bigint PRIMARY KEY REFERENCES public.users(id) ON DELETE CASCADE,
    screen text NOT NULL,
    language text CHECK (language IS NULL OR language IN ('bn', 'en')),
    button_map jsonb NOT NULL DEFAULT '{}'::jsonb,
    keyboard_rows jsonb NOT NULL DEFAULT '[]'::jsonb,
    state_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL DEFAULT (now() + interval '24 hours')
);

-- ============================================================================
-- SECTION 2: SAFE LIVE-DATABASE UPGRADES (Idempotent — folds in all migrations)
-- Adds any newer columns and refreshes CHECK constraints without touching data.
-- ============================================================================

-- Ensure newer columns exist on existing live tables
ALTER TABLE public.users
    ADD COLUMN IF NOT EXISTS username text,
    ADD COLUMN IF NOT EXISTS language text,
    ADD COLUMN IF NOT EXISTS notifications_on boolean NOT NULL DEFAULT true,
    ADD COLUMN IF NOT EXISTS is_blocked boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN IF NOT EXISTS last_seen_at timestamptz NOT NULL DEFAULT now();

ALTER TABLE public.categories
    ADD COLUMN IF NOT EXISTS is_visible boolean NOT NULL DEFAULT true;

ALTER TABLE public.events
    ADD COLUMN IF NOT EXISTS prize_pool_amount numeric,
    ADD COLUMN IF NOT EXISTS prize_token text,
    ADD COLUMN IF NOT EXISTS locked_fields jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS needs_review boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS review_reason text,
    ADD COLUMN IF NOT EXISTS notify_on_change boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS leaderboard_url text,
    ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now();

ALTER TABLE public.event_details
    ADD COLUMN IF NOT EXISTS reward_text text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS rank_table_json jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS extra_json jsonb NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE public.notifications_log
    ADD COLUMN IF NOT EXISTS dedupe_key text,
    ADD COLUMN IF NOT EXISTS sent_count int NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS failed_count int NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS suppressed boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS suppressed_reason text;

ALTER TABLE public.checker_state
    ADD COLUMN IF NOT EXISTS last_run_at timestamptz,
    ADD COLUMN IF NOT EXISTS last_success_at timestamptz,
    ADD COLUMN IF NOT EXISTS last_error text,
    ADD COLUMN IF NOT EXISTS consecutive_failures int NOT NULL DEFAULT 0;

ALTER TABLE public.error_logs
    ADD COLUMN IF NOT EXISTS event_id uuid,
    ADD COLUMN IF NOT EXISTS event_name text,
    ADD COLUMN IF NOT EXISTS traceback_short text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS bot_action text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS retry_count int NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS occurrence_count int NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS first_seen_at timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN IF NOT EXISTS last_seen_at timestamptz NOT NULL DEFAULT now();

ALTER TABLE public.user_sessions
    ADD COLUMN IF NOT EXISTS language text,
    ADD COLUMN IF NOT EXISTS button_map jsonb NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN IF NOT EXISTS keyboard_rows jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS state_json jsonb NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN IF NOT EXISTS expires_at timestamptz NOT NULL DEFAULT (now() + interval '24 hours');

-- Refresh CHECK constraints safely on existing live databases (folds in 'gemini' & all code components)
ALTER TABLE public.users
    DROP CONSTRAINT IF EXISTS users_language_check;
ALTER TABLE public.users
    ADD CONSTRAINT users_language_check CHECK (language IS NULL OR language IN ('bn', 'en'));

ALTER TABLE public.admins
    DROP CONSTRAINT IF EXISTS admins_role_check;
ALTER TABLE public.admins
    ADD CONSTRAINT admins_role_check CHECK (role IN ('owner', 'admin'));

ALTER TABLE public.categories
    ADD COLUMN IF NOT EXISTS is_visible boolean NOT NULL DEFAULT true;

ALTER TABLE public.events
    DROP CONSTRAINT IF EXISTS events_event_type_check;
ALTER TABLE public.categories
    ADD COLUMN IF NOT EXISTS is_visible boolean NOT NULL DEFAULT true;

ALTER TABLE public.events
    ADD CONSTRAINT events_event_type_check CHECK (
        event_type IN ('spot_tournament', 'alpha_trading', 'alpha_points', 'defi', 'booster')
    );

ALTER TABLE public.categories
    ADD COLUMN IF NOT EXISTS is_visible boolean NOT NULL DEFAULT true;

ALTER TABLE public.events
    DROP CONSTRAINT IF EXISTS events_status_check;
ALTER TABLE public.categories
    ADD COLUMN IF NOT EXISTS is_visible boolean NOT NULL DEFAULT true;

ALTER TABLE public.events
    ADD CONSTRAINT events_status_check CHECK (
        status IN ('upcoming', 'running', 'ended', 'hidden', 'deleted')
    );

ALTER TABLE public.event_details
    DROP CONSTRAINT IF EXISTS event_details_language_check;
ALTER TABLE public.event_details
    ADD CONSTRAINT event_details_language_check CHECK (language IN ('bn', 'en'));

ALTER TABLE public.notifications_log
    DROP CONSTRAINT IF EXISTS notifications_log_kind_check;
ALTER TABLE public.notifications_log
    ADD CONSTRAINT notifications_log_kind_check CHECK (
        kind IN ('new_event', 'leaderboard', 'ending_soon', 'ended')
    );

ALTER TABLE public.error_logs
    DROP CONSTRAINT IF EXISTS error_logs_severity_check;
ALTER TABLE public.error_logs
    ADD CONSTRAINT error_logs_severity_check CHECK (
        severity IN ('INFO', 'WARNING', 'ERROR', 'CRITICAL')
    );

ALTER TABLE public.error_logs
    DROP CONSTRAINT IF EXISTS error_logs_component_check;
ALTER TABLE public.error_logs
    ADD CONSTRAINT error_logs_component_check CHECK (
        component IN (
            'announcements', 'alpha', 'web3', 'leaderboard', 'onchain',
            'notify', 'telegram', 'db', 'admin', 'wizard', 'cache',
            'health', 'gemini', 'main'
        )
    );

ALTER TABLE public.user_sessions
    DROP CONSTRAINT IF EXISTS user_sessions_language_check;
ALTER TABLE public.user_sessions
    ADD CONSTRAINT user_sessions_language_check CHECK (language IS NULL OR language IN ('bn', 'en'));

-- ============================================================================
-- SECTION 3: INDEXES & DEDUPLICATION CONSTRAINTS (Idempotent)
-- ============================================================================

CREATE INDEX IF NOT EXISTS idx_events_status_subcat_end
    ON public.events (status, subcategory_id, end_at);

CREATE INDEX IF NOT EXISTS idx_events_status_hidden_subcat_end
    ON public.events (status, is_hidden, subcategory_id, end_at);

CREATE INDEX IF NOT EXISTS idx_events_type_status_hidden_end
    ON public.events (event_type, status, is_hidden, end_at);

CREATE INDEX IF NOT EXISTS idx_events_source_id
    ON public.events (source, source_event_id);

CREATE INDEX IF NOT EXISTS idx_events_official_url
    ON public.events (official_url);

CREATE INDEX IF NOT EXISTS idx_events_official_url_rtrim
    ON public.events (rtrim(official_url, '/'));

CREATE INDEX IF NOT EXISTS idx_leaderboard_event_fetched
    ON public.leaderboard_snapshots (event_id, fetched_at DESC);

CREATE INDEX IF NOT EXISTS idx_leaderboard_event_hash
    ON public.leaderboard_snapshots (event_id, snapshot_hash);

CREATE INDEX IF NOT EXISTS idx_defi_mints_event_recipient
    ON public.defi_mints (event_id, recipient);

CREATE INDEX IF NOT EXISTS idx_users_notifications_on
    ON public.users (notifications_on);

CREATE INDEX IF NOT EXISTS idx_users_notifiable
    ON public.users (id)
    WHERE notifications_on = true AND is_blocked = false;

CREATE INDEX IF NOT EXISTS idx_users_username_lower
    ON public.users (lower(username));

CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_log_unique_dedupe
    ON public.notifications_log (event_id, kind, dedupe_key)
    WHERE dedupe_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_error_logs_last_seen
    ON public.error_logs (last_seen_at DESC);

CREATE INDEX IF NOT EXISTS idx_error_logs_severity_last_seen
    ON public.error_logs (severity, last_seen_at DESC);

CREATE INDEX IF NOT EXISTS idx_error_logs_component_last_seen
    ON public.error_logs (component, last_seen_at DESC);

CREATE INDEX IF NOT EXISTS idx_error_logs_dedupe_hash
    ON public.error_logs (dedupe_hash);

CREATE INDEX IF NOT EXISTS idx_user_sessions_expires_at
    ON public.user_sessions (expires_at);

-- ============================================================================
-- SECTION 4: EXACT 3-CATEGORY / 5-SUBCATEGORY TREE (Idempotent Upsert)
-- ============================================================================

INSERT INTO public.categories (key, name_bn, name_en, sort_order) VALUES
    ('binance_internal', 'বাইন্যান্স ইন্টারনাল', 'Binance Internal', 1),
    ('binance_web3',     'বাইন্যান্স ওয়েব৩',    'Binance Web3',     2),
    ('binance_alpha',    'বাইন্যান্স আলফা',     'Binance Alpha',    3)
ON CONFLICT (key) DO UPDATE
SET name_bn = EXCLUDED.name_bn,
    name_en = EXCLUDED.name_en,
    sort_order = EXCLUDED.sort_order;

INSERT INTO public.subcategories (category_id, key, name_bn, name_en, sort_order)
SELECT c.id, v.key, v.name_bn, v.name_en, v.sort_order
FROM (VALUES
    ('binance_internal', 'spot_trading_tournament',   'স্পট ট্রেডিং টুর্নামেন্ট', 'Spot Trading Tournament',   1),
    ('binance_web3',     'defi_event',                'DeFi ইভেন্ট',             'DeFi Event',                1),
    ('binance_web3',     'booster_campaign',          'বুস্টার ক্যাম্পেইন',       'Booster Campaign',          2),
    ('binance_alpha',    'alpha_points_events',       'আলফা পয়েন্টস ইভেন্ট',     'Alpha Points Events',       1),
    ('binance_alpha',    'alpha_trading_competition', 'আলফা ট্রেডিং কম্পিটিশন',  'Alpha Trading Competition', 2)
) AS v(cat_key, key, name_bn, name_en, sort_order)
JOIN public.categories c ON c.key = v.cat_key
ON CONFLICT (key) DO UPDATE
SET category_id = EXCLUDED.category_id,
    name_bn = EXCLUDED.name_bn,
    name_en = EXCLUDED.name_en,
    sort_order = EXCLUDED.sort_order;
