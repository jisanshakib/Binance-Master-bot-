-- ============================================================================
-- Binance Events Telegram Bot — ONE Complete Database SQL File (db/schema.sql)
-- ============================================================================
-- Schema Version : 2.2.5 (base 2.1.0 + v2.2.5 atomic notification claims & per-user dedupe)
-- Last Updated   : 2026-12-20 (v2.2.5 atomic notification claims; base 2.1.0 from 2026-12-13)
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
    first_name text,
    last_name text,
    language text CHECK (language IS NULL OR language IN ('bn', 'en')),
    notifications_on boolean NOT NULL DEFAULT true,
    sub_binance_internal boolean NOT NULL DEFAULT true,
    sub_binance_web3 boolean NOT NULL DEFAULT true,
    sub_binance_alpha boolean NOT NULL DEFAULT true,
    sub_alpha_claim boolean NOT NULL DEFAULT true,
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
        event_type IN ('spot_tournament', 'alpha_trading', 'alpha_points', 'defi', 'booster', 'pre_tge')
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
    kind text NOT NULL CHECK (
        kind IN (
            'new_event', 'leaderboard', 'ending_soon', 'ended',
            'countdown', 'final_leaderboard', 'pending_review',
            'alpha_round_start', 'alpha_mult_drop', 'alpha_round_end', 'alpha_claim_deadline',
            'alpha_claim_live', 'alpha_claim_phase', 'alpha_claim_ending',
            'defi_equal_share_update',
            'booster_slots_low', 'booster_slots_full', 'booster_claim_ending',
            'pre_tge_commit_started', 'pre_tge_commit_ended', 'pre_tge_allocation',
            'feature_toggle'
        )
    ),
    dedupe_key text,
    sent_at timestamptz NOT NULL DEFAULT now(),
    sent_count int NOT NULL DEFAULT 0,
    failed_count int NOT NULL DEFAULT 0,
    suppressed boolean NOT NULL DEFAULT false,
    suppressed_reason text,
    status text NOT NULL DEFAULT 'sent' CHECK (
        status IN ('claimed', 'sending', 'sent', 'suppressed', 'failed')
    ),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- 10b. Per-User Notification Deliveries (crash-safe resume + DB-enforced zero per-user duplicate)
CREATE TABLE IF NOT EXISTS public.notification_deliveries (
    id bigserial PRIMARY KEY,
    claim_id bigint REFERENCES public.notifications_log(id) ON DELETE CASCADE,
    event_id uuid REFERENCES public.events(id) ON DELETE CASCADE,
    scope_key text NOT NULL DEFAULT 'global',
    kind text NOT NULL,
    dedupe_key text NOT NULL,
    user_id bigint NOT NULL,
    status text NOT NULL DEFAULT 'claimed' CHECK (
        status IN ('claimed', 'sent', 'blocked', 'failed', 'suppressed')
    ),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_notification_deliveries_identity_user UNIQUE (scope_key, kind, dedupe_key, user_id)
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
            'announcements', 'alpha', 'web3', 'booster', 'leaderboard', 'onchain',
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
    screen_message_id bigint,
    screen_message_sent_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL DEFAULT (now() + interval '24 hours')
);

-- 15. Per-User Rate Limit Penalties (persisted so active pauses/escalations survive restarts)
CREATE TABLE IF NOT EXISTS public.user_rate_penalties (
    user_id bigint PRIMARY KEY,
    username text,
    violation_count int NOT NULL DEFAULT 0,
    paused_until timestamptz,
    last_violation_at timestamptz,
    penalties_today int NOT NULL DEFAULT 0,
    penalties_today_date date,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- 16. Event Retention Tombstones (prevents deleted >20d-old events from resurrecting in checkers)
CREATE TABLE IF NOT EXISTS public.event_retention_tombstones (
    source text NOT NULL,
    source_event_id text NOT NULL,
    official_url text,
    event_type text,
    ended_at timestamptz,
    deleted_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source, source_event_id)
);

-- 17. Lightweight Ended-First-Seen Markers (blocks repeated re-parse/Gemini calls on already-ended sources;
--     NOT a permanent retention tombstone — cleared automatically if the source later extends end_at into the future)
CREATE TABLE IF NOT EXISTS public.ended_first_seen_markers (
    source text NOT NULL,
    source_event_id text NOT NULL,
    official_url text,
    seen_end_at timestamptz NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source, source_event_id)
);

-- ============================================================================
-- SECTION 2: SAFE LIVE-DATABASE UPGRADES (Idempotent — folds in all migrations)
-- Adds any newer columns and refreshes CHECK constraints without touching data.
-- ============================================================================

-- Ensure newer columns exist on existing live tables
ALTER TABLE public.users
    ADD COLUMN IF NOT EXISTS username text,
    ADD COLUMN IF NOT EXISTS first_name text,
    ADD COLUMN IF NOT EXISTS last_name text,
    ADD COLUMN IF NOT EXISTS language text,
    ADD COLUMN IF NOT EXISTS notifications_on boolean NOT NULL DEFAULT true,
    ADD COLUMN IF NOT EXISTS sub_binance_internal boolean NOT NULL DEFAULT true,
    ADD COLUMN IF NOT EXISTS sub_binance_web3 boolean NOT NULL DEFAULT true,
    ADD COLUMN IF NOT EXISTS sub_binance_alpha boolean NOT NULL DEFAULT true,
    ADD COLUMN IF NOT EXISTS sub_alpha_claim boolean NOT NULL DEFAULT true,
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
    ADD COLUMN IF NOT EXISTS screen_message_id bigint,
    ADD COLUMN IF NOT EXISTS screen_message_sent_at timestamptz,
    ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN IF NOT EXISTS expires_at timestamptz NOT NULL DEFAULT (now() + interval '24 hours');

ALTER TABLE public.user_rate_penalties
    ADD COLUMN IF NOT EXISTS username text,
    ADD COLUMN IF NOT EXISTS violation_count int NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS paused_until timestamptz,
    ADD COLUMN IF NOT EXISTS last_violation_at timestamptz,
    ADD COLUMN IF NOT EXISTS penalties_today int NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS penalties_today_date date,
    ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now();

ALTER TABLE public.event_retention_tombstones
    ADD COLUMN IF NOT EXISTS official_url text,
    ADD COLUMN IF NOT EXISTS event_type text,
    ADD COLUMN IF NOT EXISTS ended_at timestamptz,
    ADD COLUMN IF NOT EXISTS deleted_at timestamptz NOT NULL DEFAULT now();

-- Refresh CHECK constraints safely on existing live databases (folds in 'gemini' & all code components)
ALTER TABLE public.users
    DROP CONSTRAINT IF EXISTS users_language_check;
ALTER TABLE public.users
    ADD CONSTRAINT users_language_check CHECK (language IS NULL OR language IN ('bn', 'en'));

ALTER TABLE public.admins
    DROP CONSTRAINT IF EXISTS admins_role_check;
ALTER TABLE public.admins
    ADD CONSTRAINT admins_role_check CHECK (role IN ('owner', 'admin'));

ALTER TABLE public.events
    DROP CONSTRAINT IF EXISTS events_event_type_check;
ALTER TABLE public.events
    ADD CONSTRAINT events_event_type_check CHECK (
        event_type IN ('spot_tournament', 'alpha_trading', 'alpha_points', 'defi', 'booster', 'pre_tge')
    );

ALTER TABLE public.events
    DROP CONSTRAINT IF EXISTS events_status_check;
ALTER TABLE public.events
    ADD CONSTRAINT events_status_check CHECK (
        status IN ('upcoming', 'running', 'ended', 'hidden', 'deleted')
    );

ALTER TABLE public.event_details
    DROP CONSTRAINT IF EXISTS event_details_language_check;
ALTER TABLE public.event_details
    ADD CONSTRAINT event_details_language_check CHECK (language IN ('bn', 'en'));

ALTER TABLE public.notifications_log
    ADD COLUMN IF NOT EXISTS status text NOT NULL DEFAULT 'sent',
    ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now();

ALTER TABLE public.notifications_log
    DROP CONSTRAINT IF EXISTS notifications_log_status_check;
ALTER TABLE public.notifications_log
    ADD CONSTRAINT notifications_log_status_check CHECK (
        status IN ('claimed', 'sending', 'sent', 'suppressed', 'failed')
    );

ALTER TABLE public.notifications_log
    DROP CONSTRAINT IF EXISTS notifications_log_kind_check;
ALTER TABLE public.notifications_log
    ADD CONSTRAINT notifications_log_kind_check CHECK (
        kind IN (
            'new_event', 'leaderboard', 'ending_soon', 'ended',
            'countdown', 'final_leaderboard', 'pending_review',
            'alpha_round_start', 'alpha_mult_drop', 'alpha_round_end', 'alpha_claim_deadline',
            'alpha_claim_live', 'alpha_claim_phase', 'alpha_claim_ending',
            'defi_equal_share_update',
            'booster_slots_low', 'booster_slots_full', 'booster_claim_ending',
            'pre_tge_commit_started', 'pre_tge_commit_ended', 'pre_tge_allocation',
            'feature_toggle'
        )
    );

-- Safe idempotent backfill for legacy needs_review events flagged before review_reason tracking
UPDATE public.events
SET review_reason = 'flagged before reason tracking — check details'
WHERE needs_review = true
  AND (review_reason IS NULL OR btrim(review_reason) = '');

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
            'announcements', 'alpha', 'web3', 'booster', 'leaderboard', 'onchain',
            'notify', 'telegram', 'db', 'admin', 'wizard', 'cache',
            'health', 'gemini', 'advisor', 'main'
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

CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_log_unique_global_dedupe
    ON public.notifications_log (kind, dedupe_key)
    WHERE event_id IS NULL AND dedupe_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_notifications_log_status_updated
    ON public.notifications_log (status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_notification_deliveries_claim_user
    ON public.notification_deliveries (claim_id, user_id);

CREATE INDEX IF NOT EXISTS idx_notification_deliveries_user
    ON public.notification_deliveries (user_id, created_at DESC);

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

CREATE INDEX IF NOT EXISTS idx_events_subcat_visible
    ON public.events (subcategory_id, status, end_at)
    WHERE is_hidden = false AND needs_review = false;

CREATE INDEX IF NOT EXISTS idx_events_published_active
    ON public.events (status, end_at ASC)
    WHERE is_hidden = false AND needs_review = false;

CREATE INDEX IF NOT EXISTS idx_events_updated_at
    ON public.events (updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_user_rate_penalties_paused_until
    ON public.user_rate_penalties (paused_until);

CREATE INDEX IF NOT EXISTS idx_user_rate_penalties_last_violation
    ON public.user_rate_penalties (last_violation_at DESC);

CREATE INDEX IF NOT EXISTS idx_user_rate_penalties_today
    ON public.user_rate_penalties (penalties_today_date);

CREATE INDEX IF NOT EXISTS idx_error_logs_dedupe_recent
    ON public.error_logs (dedupe_hash, last_seen_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_audit_log_created_at
    ON public.audit_log (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_events_end_at
    ON public.events (end_at);

CREATE INDEX IF NOT EXISTS idx_events_needs_review_subcat_created
    ON public.events (subcategory_id, created_at DESC, id DESC)
    WHERE needs_review = true AND status != 'deleted' AND is_hidden = false;

CREATE INDEX IF NOT EXISTS idx_event_retention_tombstones_url_rtrim
    ON public.event_retention_tombstones (lower(rtrim(official_url, '/')))
    WHERE official_url IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_event_retention_tombstones_deleted_at
    ON public.event_retention_tombstones (deleted_at DESC);

CREATE INDEX IF NOT EXISTS idx_ended_first_seen_markers_url_rtrim
    ON public.ended_first_seen_markers (lower(rtrim(official_url, '/')))
    WHERE official_url IS NOT NULL;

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
    ('binance_web3',     'pre_tge',                   'Pre-TGE',                 'Pre-TGE',                   3),
    ('binance_alpha',    'alpha_points_events',       'আলফা পয়েন্টস ইভেন্ট',     'Alpha Points Events',       1),
    ('binance_alpha',    'alpha_trading_competition', 'আলফা ট্রেডিং কম্পিটিশন',  'Alpha Trading Competition', 2)
) AS v(cat_key, key, name_bn, name_en, sort_order)
JOIN public.categories c ON c.key = v.cat_key
ON CONFLICT (key) DO UPDATE
SET category_id = EXCLUDED.category_id,
    name_bn = EXCLUDED.name_bn,
    name_en = EXCLUDED.name_en,
    sort_order = EXCLUDED.sort_order;

-- Safe idempotent migration: separate pure Pre-TGE rows out of Booster Campaign into Web3 Pre-TGE (no duplicates)
UPDATE public.events e
SET event_type = 'pre_tge',
    subcategory_id = s_pre.id
FROM public.subcategories s_pre,
     public.event_details d_en
WHERE s_pre.key = 'pre_tge'
  AND d_en.event_id = e.id
  AND d_en.language = 'en'
  AND e.event_type = 'booster'
  AND e.status != 'deleted'
  AND lower(d_en.title) ~ 'pre[- ]?tge'
  AND lower(d_en.title) NOT LIKE '%booster%';

-- ============================================================================
-- SECTION 5: BME PREMIUM SUBSCRIPTION SYSTEM (v2.0.7 — Idempotent & Live-Safe)
-- Creates/alters tables BEFORE attaching FKs guarded via information_schema +
-- pg_constraint DO blocks so both fresh DBs and existing live DBs run cleanly.
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.subscriptions (
    user_id                 BIGINT PRIMARY KEY,
    plan                    TEXT NOT NULL DEFAULT 'monthly',
    starts_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at              TIMESTAMPTZ,
    unlimited               BOOLEAN NOT NULL DEFAULT false,
    source                  TEXT NOT NULL DEFAULT 'payment'
                            CHECK (source IN ('payment', 'admin', 'owner', 'channel', 'gift')),
    status                  TEXT NOT NULL DEFAULT 'active'
                            CHECK (status IN ('active', 'expired', 'cancelled')),
    renew_reminder_sent_for TIMESTAMPTZ,
    expiry_notified_for     TIMESTAMPTZ,
    granted_by              BIGINT,
    cancelled_by            BIGINT,
    cancelled_at            TIMESTAMPTZ,
    cancel_reason           TEXT,
    note                    TEXT,
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.premium_gift_log (
    id                     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    request_id             TEXT UNIQUE,
    admin_id               BIGINT NOT NULL,
    target_user_id         BIGINT NOT NULL,
    days                   INTEGER NOT NULL CHECK (days >= 1 AND days <= 365),
    old_expires_at         TIMESTAMPTZ,
    new_expires_at         TIMESTAMPTZ NOT NULL,
    notification_delivered BOOLEAN NOT NULL DEFAULT false,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.payments (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tx_hash         TEXT NOT NULL UNIQUE,
    user_id         BIGINT NOT NULL,
    plan_months     INTEGER NOT NULL DEFAULT 1,
    days_granted    INTEGER NOT NULL DEFAULT 30,
    required_amount NUMERIC(20, 6) NOT NULL,
    amount          NUMERIC(20, 6) NOT NULL,
    sender          TEXT NOT NULL,
    recipient       TEXT NOT NULL,
    token_contract  TEXT NOT NULL,
    block_number    BIGINT,
    tx_timestamp    TIMESTAMPTZ,
    status          TEXT NOT NULL DEFAULT 'verified'
                    CHECK (status IN ('verified', 'overpaid')),
    verified_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.channel_admin_applications (
    id                     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id                BIGINT NOT NULL,
    username               TEXT NOT NULL,
    contact_username       TEXT,
    channel_link           TEXT NOT NULL,
    canonical_channel_key  TEXT,
    subs                   INTEGER NOT NULL DEFAULT 0 CHECK (subs >= 0),
    member_count_at_submit INTEGER,
    checked_at             TIMESTAMPTZ,
    status                 TEXT NOT NULL DEFAULT 'pending'
                           CHECK (status IN ('pending', 'approved', 'rejected')),
    review_note            TEXT,
    reviewed_by            BIGINT,
    reviewed_at            TIMESTAMPTZ,
    released_by            BIGINT,
    released_at            TIMESTAMPTZ,
    is_legacy_duplicate    BOOLEAN NOT NULL DEFAULT false,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Safe idempotent upgrades for existing live v2.0.0–v2.0.6 databases
ALTER TABLE public.subscriptions
    DROP CONSTRAINT IF EXISTS subscriptions_source_check;
ALTER TABLE public.subscriptions
    ADD CONSTRAINT subscriptions_source_check
    CHECK (source IN ('payment', 'admin', 'owner', 'channel', 'gift'));
ALTER TABLE public.subscriptions
    ADD COLUMN IF NOT EXISTS cancelled_by BIGINT,
    ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS cancel_reason TEXT;

ALTER TABLE public.channel_admin_applications
    ADD COLUMN IF NOT EXISTS contact_username TEXT,
    ADD COLUMN IF NOT EXISTS canonical_channel_key TEXT,
    ADD COLUMN IF NOT EXISTS member_count_at_submit INTEGER,
    ADD COLUMN IF NOT EXISTS checked_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS released_by BIGINT,
    ADD COLUMN IF NOT EXISTS released_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS is_legacy_duplicate BOOLEAN NOT NULL DEFAULT false;

-- Backfill canonical_channel_key idempotently on pre-existing rows (lowercase public handle, no @)
UPDATE public.channel_admin_applications
SET canonical_channel_key = lower(
        regexp_replace(
            regexp_replace(
                regexp_replace(
                    split_part(btrim(channel_link), '?', 1),
                    '^https?://(www\.)?(t\.me|telegram\.me)/', '', 'i'
                ),
                '^@+', ''
            ),
            '/.*$', ''
        )
    )
WHERE canonical_channel_key IS NULL
  AND channel_link IS NOT NULL
  AND btrim(channel_link) <> ''
  AND channel_link !~* '(t\.me|telegram\.me)/(\+|joinchat/)';

-- Flag any pre-existing active duplicate rows without deleting or revoking existing grants,
-- so the unique partial index installs cleanly and blocks ALL new duplicates at DB level.
WITH ranked AS (
    SELECT id,
           ROW_NUMBER() OVER (
               PARTITION BY canonical_channel_key
               ORDER BY CASE status WHEN 'approved' THEN 0 ELSE 1 END, created_at ASC, id ASC
           ) AS rn
    FROM public.channel_admin_applications
    WHERE canonical_channel_key IS NOT NULL
      AND status IN ('pending', 'approved')
      AND released_at IS NULL
)
UPDATE public.channel_admin_applications a
SET is_legacy_duplicate = true
FROM ranked r
WHERE a.id = r.id
  AND r.rn > 1
  AND a.is_legacy_duplicate = false;

CREATE TABLE IF NOT EXISTS public.premium_settings (
    key         TEXT PRIMARY KEY,
    value_json  JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_by  BIGINT,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.feature_flags (
    feature     TEXT PRIMARY KEY,
    is_free     BOOLEAN NOT NULL DEFAULT false,
    updated_by  BIGINT,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Guarded idempotent FK attachment (verifies referenced public.users column exists first)
DO $$
DECLARE
    users_pk_col TEXT;
BEGIN
    SELECT c.column_name
    INTO users_pk_col
    FROM information_schema.columns c
    WHERE c.table_schema = 'public'
      AND c.table_name = 'users'
      AND c.column_name IN ('id', 'user_id')
    ORDER BY CASE c.column_name WHEN 'id' THEN 0 ELSE 1 END
    LIMIT 1;

    IF users_pk_col IS NOT NULL THEN
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = 'public.subscriptions'::regclass
              AND contype = 'f'
        ) THEN
            EXECUTE format(
                'ALTER TABLE public.subscriptions ADD CONSTRAINT subscriptions_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(%I) ON DELETE CASCADE',
                users_pk_col
            );
        END IF;

        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = 'public.payments'::regclass
              AND contype = 'f'
        ) THEN
            EXECUTE format(
                'ALTER TABLE public.payments ADD CONSTRAINT payments_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(%I) ON DELETE CASCADE',
                users_pk_col
            );
        END IF;

        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = 'public.channel_admin_applications'::regclass
              AND contype = 'f'
        ) THEN
            EXECUTE format(
                'ALTER TABLE public.channel_admin_applications ADD CONSTRAINT channel_admin_applications_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(%I) ON DELETE CASCADE',
                users_pk_col
            );
        END IF;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_subscriptions_status_expires
    ON public.subscriptions (status, expires_at)
    WHERE unlimited = false;

CREATE INDEX IF NOT EXISTS idx_payments_user_verified
    ON public.payments (user_id, verified_at DESC);

CREATE INDEX IF NOT EXISTS idx_channel_apps_status_created
    ON public.channel_admin_applications (status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_channel_apps_user_created
    ON public.channel_admin_applications (user_id, created_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS uq_channel_apps_canonical_active
    ON public.channel_admin_applications (canonical_channel_key)
    WHERE canonical_channel_key IS NOT NULL
      AND status IN ('pending', 'approved')
      AND released_at IS NULL
      AND is_legacy_duplicate = false;

CREATE INDEX IF NOT EXISTS idx_channel_apps_canonical_user_status
    ON public.channel_admin_applications (canonical_channel_key, user_id, status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_channel_apps_user_active
    ON public.channel_admin_applications (user_id)
    WHERE status IN ('pending', 'approved') AND released_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_premium_gift_log_target_created
    ON public.premium_gift_log (target_user_id, created_at DESC);

-- Idempotent default premium settings (monthly_fee_usdt stays empty until owner sets it!)
INSERT INTO public.premium_settings (key, value_json) VALUES
    ('monthly_fee_usdt', '{"value": ""}'::jsonb),
    ('payment_wallet', '{"value": ""}'::jsonb),
    ('support_usernames', '{"value": []}'::jsonb),
    ('min_months', '{"value": 1}'::jsonb),
    ('max_months', '{"value": 12}'::jsonb),
    ('min_channel_subs', '{"value": 3000}'::jsonb),
    ('custom_plans', '{"value": []}'::jsonb),
    ('free_for_everyone', '{"value": false}'::jsonb),
    ('channel_admins_free_enabled', '{"value": true}'::jsonb),
    ('free_trial_enabled', '{"value": false}'::jsonb)
ON CONFLICT (key) DO NOTHING;

-- Migrate untouched default min_channel_subs from 5000 -> 3000 (v2.0.6)
UPDATE public.premium_settings
SET value_json = '{"value": 3000}'::jsonb
WHERE key = 'min_channel_subs'
  AND updated_by IS NULL
  AND value_json = '{"value": 5000}'::jsonb;

-- Clear legacy v2.0.0 auto-seeded '5' ONLY if never explicitly set by an owner/admin
UPDATE public.premium_settings
SET value_json = '{"value": ""}'::jsonb
WHERE key = 'monthly_fee_usdt'
  AND updated_by IS NULL
  AND value_json = '{"value": "5"}'::jsonb;

-- Idempotent default feature flags (owner/admin can toggle Free vs Premium anytime)
INSERT INTO public.feature_flags (feature, is_free) VALUES
    ('spot_tournament',           false),
    ('web3_defi',                 false),
    ('web3_booster',              false),
    ('web3_pre_tge',              false),
    ('alpha_points',              false),
    ('alpha_trading',             false),
    ('calculators',               false),
    ('leaderboard_notifications', false),
    ('new_event_notifications',   false),
    ('join_guides',               false),
    ('binance_internal',          false),
    ('binance_web3',              false),
    ('binance_alpha',             false),
    ('notifications',             false),
    ('live_data',                 false),
    ('equal_share_priority',      false),
    -- Tools / Alerts / Details 14 granular feature flags (v2.1.0)
    ('tools_price',               false),
    ('tools_chart',               false),
    ('tools_hourly',              false),
    ('tools_search',              false),
    ('tools_info',                false),
    ('tools_top_losers',          false),
    ('alerts_price',              false),
    ('alerts_whale',              false),
    ('alerts_spike',              false),
    ('details_airdrops',          false),
    ('details_upcoming',          false),
    ('details_project',           false),
    ('details_backers',           false),
    ('details_unlocks',           false)
ON CONFLICT (feature) DO NOTHING;

-- ============================================================================
-- SECTION 6: TOOLS / ALERTS / DETAILS TABLES (v2.1.0 — Idempotent & Additive)
-- Separate from events so the 20-day event clearing job NEVER deletes
-- Airdrop history, curated Details, or user Alert settings.
-- ============================================================================

-- 1. Cached Binance Alpha token directory (rows flagged offline, never hard-deleted)
CREATE TABLE IF NOT EXISTS public.alpha_tokens (
    token_id           TEXT PRIMARY KEY,
    alpha_id           TEXT,
    symbol             TEXT NOT NULL,
    name               TEXT NOT NULL DEFAULT '',
    chain_id           TEXT,
    chain_name         TEXT,
    contract_address   TEXT,
    icon_url           TEXT,
    decimals           INTEGER,
    denomination       NUMERIC,
    mul_point          NUMERIC,
    offline            BOOLEAN NOT NULL DEFAULT false,
    offsell            BOOLEAN NOT NULL DEFAULT false,
    listing_time       TIMESTAMPTZ,
    price              NUMERIC,
    percent_change_24h NUMERIC,
    volume_24h         NUMERIC,
    market_cap         NUMERIC,
    fdv                NUMERIC,
    liquidity          NUMERIC,
    total_supply       NUMERIC,
    circulating_supply NUMERIC,
    holders            BIGINT,
    price_high_24h     NUMERIC,
    price_low_24h      NUMERIC,
    online_tge         BOOLEAN NOT NULL DEFAULT false,
    online_airdrop     BOOLEAN NOT NULL DEFAULT false,
    last_seen_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    raw_updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_alpha_tokens_symbol_lower
    ON public.alpha_tokens (lower(symbol));
CREATE INDEX IF NOT EXISTS idx_alpha_tokens_contract_lower
    ON public.alpha_tokens (lower(contract_address))
    WHERE contract_address IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_alpha_tokens_alpha_id
    ON public.alpha_tokens (alpha_id)
    WHERE alpha_id IS NOT NULL;

-- 2. Shared cross-user market cache (1,000 users = 1 upstream call inside TTL)
CREATE TABLE IF NOT EXISTS public.market_cache (
    cache_key  TEXT PRIMARY KEY,
    payload    JSONB NOT NULL DEFAULT '{}'::jsonb,
    source     TEXT NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_market_cache_expires_at
    ON public.market_cache (expires_at);

-- 3. Verified CoinGecko ID mapping (contract_exact beats symbol_name; unmatched negative-cached)
CREATE TABLE IF NOT EXISTS public.coingecko_id_map (
    token_id         TEXT PRIMARY KEY,
    symbol           TEXT NOT NULL DEFAULT '',
    contract_address TEXT,
    coingecko_id     TEXT,
    match_method     TEXT NOT NULL DEFAULT 'unmatched'
                     CHECK (match_method IN ('contract_exact', 'symbol_name', 'manual', 'unmatched')),
    verified_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 4. Per-user Alerts master toggles (independent of event notifications & other users)
CREATE TABLE IF NOT EXISTS public.user_alert_settings (
    user_id             BIGINT PRIMARY KEY,
    price_alert_enabled BOOLEAN NOT NULL DEFAULT false,
    whale_alert_enabled BOOLEAN NOT NULL DEFAULT false,
    spike_alert_enabled BOOLEAN NOT NULL DEFAULT false,
    initialized         BOOLEAN NOT NULL DEFAULT false,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 5. User-configured Price Alerts (above/below, one-shot or repeat with hysteresis)
CREATE TABLE IF NOT EXISTS public.price_alerts (
    id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id            BIGINT NOT NULL,
    token_id           TEXT NOT NULL,
    symbol             TEXT NOT NULL DEFAULT '',
    direction          TEXT NOT NULL CHECK (direction IN ('above', 'below')),
    target_price       NUMERIC NOT NULL CHECK (target_price > 0),
    repeat_mode        BOOLEAN NOT NULL DEFAULT false,
    armed              BOOLEAN NOT NULL DEFAULT true,
    enabled            BOOLEAN NOT NULL DEFAULT true,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    triggered_at       TIMESTAMPTZ,
    last_checked_price NUMERIC,
    dedup_key          TEXT UNIQUE
);

CREATE INDEX IF NOT EXISTS idx_price_alerts_user
    ON public.price_alerts (user_id, enabled, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_price_alerts_enabled_token
    ON public.price_alerts (token_id)
    WHERE enabled = true;

-- 6. User-configured Whale Alerts + seen aggregate trades dedup table
CREATE TABLE IF NOT EXISTS public.whale_alerts (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id         BIGINT NOT NULL,
    token_id        TEXT,
    symbol          TEXT NOT NULL DEFAULT '',
    min_amount_usdt NUMERIC NOT NULL CHECK (min_amount_usdt > 0),
    side            TEXT NOT NULL DEFAULT 'both' CHECK (side IN ('buy', 'sell', 'both')),
    enabled         BOOLEAN NOT NULL DEFAULT true,
    last_fired_at   TIMESTAMPTZ,
    pending_count   INTEGER NOT NULL DEFAULT 0,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_whale_alerts_user
    ON public.whale_alerts (user_id, enabled, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_whale_alerts_enabled_token
    ON public.whale_alerts (token_id)
    WHERE enabled = true;

CREATE TABLE IF NOT EXISTS public.whale_seen_trades (
    token_id           TEXT NOT NULL,
    aggregate_trade_id BIGINT NOT NULL,
    seen_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (token_id, aggregate_trade_id)
);

CREATE INDEX IF NOT EXISTS idx_whale_seen_trades_seen_at
    ON public.whale_seen_trades (seen_at);

-- 7. User-configured Spike Alerts (restart-safe cooldown in last_fired_at)
CREATE TABLE IF NOT EXISTS public.spike_alerts (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id             BIGINT NOT NULL,
    token_id            TEXT,
    symbol              TEXT NOT NULL DEFAULT '',
    min_percent         NUMERIC NOT NULL CHECK (min_percent > 0),
    window_minutes      INTEGER NOT NULL DEFAULT 60 CHECK (window_minutes IN (15, 60)),
    min_volume_multiple NUMERIC NOT NULL DEFAULT 1 CHECK (min_volume_multiple >= 1),
    direction           TEXT NOT NULL DEFAULT 'both' CHECK (direction IN ('up', 'down', 'both')),
    enabled             BOOLEAN NOT NULL DEFAULT true,
    last_fired_at       TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_spike_alerts_user
    ON public.spike_alerts (user_id, enabled, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_spike_alerts_enabled_token
    ON public.spike_alerts (token_id)
    WHERE enabled = true;

-- 8. One-shot 24h Unlock Reminders (protected notification, deduped across restarts)
CREATE TABLE IF NOT EXISTS public.unlock_reminders (
    id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id    BIGINT NOT NULL,
    curated_id UUID NOT NULL,
    symbol     TEXT NOT NULL,
    unlock_at  TIMESTAMPTZ NOT NULL,
    enabled    BOOLEAN NOT NULL DEFAULT true,
    fired_at   TIMESTAMPTZ,
    dedup_key  TEXT UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_unlock_reminders_enabled
    ON public.unlock_reminders (unlock_at)
    WHERE enabled = true AND fired_at IS NULL;

-- 9. Alert Deliveries (idempotent dedup log + 24h admin counts)
CREATE TABLE IF NOT EXISTS public.alert_deliveries (
    id              BIGSERIAL PRIMARY KEY,
    user_id         BIGINT NOT NULL,
    alert_type      TEXT NOT NULL CHECK (alert_type IN ('price', 'whale', 'spike', 'unlock')),
    dedup_key       TEXT NOT NULL UNIQUE,
    payload_summary TEXT NOT NULL DEFAULT '',
    sent_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    delivery_status TEXT NOT NULL DEFAULT 'sent' CHECK (delivery_status IN ('claimed', 'sent', 'failed', 'blocked')),
    error_class     TEXT
);

ALTER TABLE public.alert_deliveries
    DROP CONSTRAINT IF EXISTS alert_deliveries_delivery_status_check;
ALTER TABLE public.alert_deliveries
    ADD CONSTRAINT alert_deliveries_delivery_status_check CHECK (
        delivery_status IN ('claimed', 'sent', 'failed', 'blocked')
    );

CREATE INDEX IF NOT EXISTS idx_alert_deliveries_sent_at
    ON public.alert_deliveries (sent_at DESC);
CREATE INDEX IF NOT EXISTS idx_alert_deliveries_user
    ON public.alert_deliveries (user_id, sent_at DESC);

-- 10. Admin-Curated Details (Airdrops / Upcoming / Project notes / Backers / Unlocks)
CREATE TABLE IF NOT EXISTS public.details_curated (
    id         UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    kind       TEXT NOT NULL CHECK (kind IN ('airdrop', 'upcoming', 'project', 'backers', 'unlocks')),
    symbol     TEXT NOT NULL,
    token_name TEXT NOT NULL DEFAULT '',
    title_bn   TEXT NOT NULL DEFAULT '',
    title_en   TEXT NOT NULL DEFAULT '',
    body_json  JSONB NOT NULL DEFAULT '{}'::jsonb,
    source_url TEXT,
    starts_at  TIMESTAMPTZ,
    ends_at    TIMESTAMPTZ,
    published  BOOLEAN NOT NULL DEFAULT false,
    created_by BIGINT,
    updated_by BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_details_curated_kind_pub
    ON public.details_curated (kind, published, starts_at DESC, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_details_curated_symbol
    ON public.details_curated (lower(symbol), kind, published);

-- 11. Provider Key Health (NEVER stores any key value or fragment!)
CREATE TABLE IF NOT EXISTS public.provider_key_health (
    key_slot                        INTEGER PRIMARY KEY CHECK (key_slot IN (1, 2, 3)),
    status                          TEXT NOT NULL DEFAULT 'unknown'
                                    CHECK (status IN ('ok', 'rate_limited', 'quota_exhausted', 'auth_failed', 'unknown')),
    last_success_at                 TIMESTAMPTZ,
    last_error_at                   TIMESTAMPTZ,
    last_error_class                TEXT,
    cooldown_until                  TIMESTAMPTZ,
    credits_used_estimate_this_month INTEGER NOT NULL DEFAULT 0,
    month_key                       TEXT NOT NULL DEFAULT ''
);

-- Idempotent default section kill switches (owner can disable Tools / Alerts / Details independently)
INSERT INTO public.premium_settings (key, value_json) VALUES
    ('kill_tools',   '{"value": false}'::jsonb),
    ('kill_alerts',  '{"value": false}'::jsonb),
    ('kill_details', '{"value": false}'::jsonb)
ON CONFLICT (key) DO NOTHING;

-- ============================================================================
-- v2.1.4 ADDITIVE SCHEMA UPGRADE (IDEMPOTENT & BACKWARD-COMPATIBLE)
-- Safe to re-run twice; never drops/truncates/deletes existing rows.
-- ============================================================================

-- 12. Persistent L2 Market & Registry Snapshot Cache (1 JSONB row per snapshot key)
CREATE TABLE IF NOT EXISTS public.market_snapshot_cache (
    snapshot_key TEXT PRIMARY KEY,
    payload_json JSONB NOT NULL,
    item_count   INTEGER NOT NULL DEFAULT 0,
    fetched_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 13. Non-integer Whale Trade Dedup Keys (for OKX/Bybit/MEXC/Gate/DEX trade hashes & IDs)
CREATE TABLE IF NOT EXISTS public.whale_seen_trade_keys (
    token_key TEXT NOT NULL,
    trade_key TEXT NOT NULL,
    seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (token_key, trade_key)
);

CREATE INDEX IF NOT EXISTS idx_whale_seen_trade_keys_seen_at
    ON public.whale_seen_trade_keys (seen_at);

-- 14. Universal Token Identity Columns on Alerts & Curated Details (additive, nullable)
ALTER TABLE public.price_alerts
    ADD COLUMN IF NOT EXISTS registry_id      TEXT,
    ADD COLUMN IF NOT EXISTS coingecko_id     TEXT,
    ADD COLUMN IF NOT EXISTS contract_address TEXT,
    ADD COLUMN IF NOT EXISTS chain_id         TEXT,
    ADD COLUMN IF NOT EXISTS alpha_id         TEXT,
    ADD COLUMN IF NOT EXISTS spot_base        TEXT,
    ADD COLUMN IF NOT EXISTS venue_hint       TEXT;

ALTER TABLE public.whale_alerts
    ADD COLUMN IF NOT EXISTS registry_id      TEXT,
    ADD COLUMN IF NOT EXISTS coingecko_id     TEXT,
    ADD COLUMN IF NOT EXISTS contract_address TEXT,
    ADD COLUMN IF NOT EXISTS chain_id         TEXT,
    ADD COLUMN IF NOT EXISTS alpha_id         TEXT,
    ADD COLUMN IF NOT EXISTS spot_base        TEXT,
    ADD COLUMN IF NOT EXISTS venue_hint       TEXT,
    ADD COLUMN IF NOT EXISTS tokens_json      JSONB NOT NULL DEFAULT '[]'::jsonb;

ALTER TABLE public.spike_alerts
    ADD COLUMN IF NOT EXISTS registry_id      TEXT,
    ADD COLUMN IF NOT EXISTS coingecko_id     TEXT,
    ADD COLUMN IF NOT EXISTS contract_address TEXT,
    ADD COLUMN IF NOT EXISTS chain_id         TEXT,
    ADD COLUMN IF NOT EXISTS alpha_id         TEXT,
    ADD COLUMN IF NOT EXISTS spot_base        TEXT,
    ADD COLUMN IF NOT EXISTS venue_hint       TEXT;

ALTER TABLE public.details_curated
    ADD COLUMN IF NOT EXISTS registry_id      TEXT,
    ADD COLUMN IF NOT EXISTS coingecko_id     TEXT,
    ADD COLUMN IF NOT EXISTS contract_address TEXT,
    ADD COLUMN IF NOT EXISTS chain_id         TEXT;

CREATE INDEX IF NOT EXISTS idx_price_alerts_registry
    ON public.price_alerts (registry_id)
    WHERE enabled = true AND registry_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_whale_alerts_registry
    ON public.whale_alerts (registry_id)
    WHERE enabled = true AND registry_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_spike_alerts_registry
    ON public.spike_alerts (registry_id)
    WHERE enabled = true AND registry_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_details_curated_registry
    ON public.details_curated (registry_id, kind, published)
    WHERE registry_id IS NOT NULL;

-- ============================================================================
-- v2.1.6 PERFORMANCE INDEXES (IDEMPOTENT & SAFE TO RE-RUN)
-- ============================================================================
CREATE INDEX IF NOT EXISTS idx_payments_verified_desc
    ON public.payments (verified_at DESC)
    WHERE status = 'verified';

CREATE INDEX IF NOT EXISTS idx_subscriptions_updated_at
    ON public.subscriptions (updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_users_last_seen_desc
    ON public.users (last_seen_at DESC);

-- ============================================================================
-- BME ADVISOR v2.2.0 SCHEMA ADDITIONS (IDEMPOTENT & SAFE TO RE-RUN)
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.advisor_profiles (
    user_id                BIGINT PRIMARY KEY,
    budget_usdt            NUMERIC(18, 4),
    alpha_points           INTEGER,
    alpha_points_stated_at TIMESTAMPTZ,
    preferred_category     TEXT,
    risk_style             TEXT CHECK (risk_style IS NULL OR risk_style IN ('safe', 'balanced', 'aggressive')),
    beginner_mode          BOOLEAN NOT NULL DEFAULT false,
    daily_brief_opt_in     BOOLEAN NOT NULL DEFAULT false,
    daily_brief_last_sent_date DATE,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.advisor_daily_usage (
    user_id          BIGINT NOT NULL,
    usage_date_dhaka DATE NOT NULL,
    question_count   INTEGER NOT NULL DEFAULT 0,
    premium_at_count BOOLEAN NOT NULL DEFAULT false,
    limit_applied    INTEGER NOT NULL DEFAULT 3,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, usage_date_dhaka)
);

CREATE INDEX IF NOT EXISTS idx_advisor_daily_usage_date
    ON public.advisor_daily_usage (usage_date_dhaka);

CREATE TABLE IF NOT EXISTS public.advisor_context (
    user_id      BIGINT PRIMARY KEY,
    context_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    expires_at   TIMESTAMPTZ NOT NULL,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_advisor_context_expires
    ON public.advisor_context (expires_at);

CREATE TABLE IF NOT EXISTS public.advisor_session_messages (
    id              BIGSERIAL PRIMARY KEY,
    user_id         BIGINT NOT NULL,
    session_id      TEXT NOT NULL,
    role            TEXT NOT NULL CHECK (role IN ('user', 'advisor', 'assistant')),
    text            TEXT NOT NULL,
    answer_payload  JSONB,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    session_expires_at TIMESTAMPTZ NOT NULL
);

ALTER TABLE public.advisor_session_messages
    DROP CONSTRAINT IF EXISTS advisor_session_messages_role_check;
ALTER TABLE public.advisor_session_messages
    ADD CONSTRAINT advisor_session_messages_role_check CHECK (role IN ('user', 'advisor', 'assistant'));

CREATE INDEX IF NOT EXISTS idx_advisor_session_msgs_user_session
    ON public.advisor_session_messages (user_id, session_id, id);
CREATE INDEX IF NOT EXISTS idx_advisor_session_msgs_expires
    ON public.advisor_session_messages (session_expires_at);

CREATE TABLE IF NOT EXISTS public.advisor_pending_actions (
    token       TEXT PRIMARY KEY,
    user_id     BIGINT NOT NULL,
    surface     TEXT NOT NULL CHECK (surface IN ('bot', 'web', 'webapp')),
    pending_kind TEXT NOT NULL CHECK (pending_kind IN ('clarification', 'confirmation', 'clarify', 'confirm')),
    intent      TEXT NOT NULL,
    parameters  JSONB NOT NULL DEFAULT '{}'::jsonb,
    options_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    consumed    BOOLEAN NOT NULL DEFAULT false,
    expires_at  TIMESTAMPTZ NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE public.advisor_pending_actions
    DROP CONSTRAINT IF EXISTS advisor_pending_actions_surface_check;
ALTER TABLE public.advisor_pending_actions
    ADD CONSTRAINT advisor_pending_actions_surface_check CHECK (surface IN ('bot', 'web', 'webapp'));

ALTER TABLE public.advisor_pending_actions
    DROP CONSTRAINT IF EXISTS advisor_pending_actions_pending_kind_check;
ALTER TABLE public.advisor_pending_actions
    ADD CONSTRAINT advisor_pending_actions_pending_kind_check CHECK (pending_kind IN ('clarification', 'confirmation', 'clarify', 'confirm'));

CREATE INDEX IF NOT EXISTS idx_advisor_pending_user_expires
    ON public.advisor_pending_actions (user_id, expires_at);

CREATE TABLE IF NOT EXISTS public.advisor_watches (
    id                       BIGSERIAL PRIMARY KEY,
    user_id                  BIGINT NOT NULL,
    event_id                 UUID NOT NULL REFERENCES public.events(id) ON DELETE CASCADE,
    created_reward_usdt      NUMERIC(18, 6),
    last_alerted_reward_usdt NUMERIC(18, 6),
    trigger_state            JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, event_id)
);

CREATE INDEX IF NOT EXISTS idx_advisor_watches_event
    ON public.advisor_watches (event_id);

CREATE TABLE IF NOT EXISTS public.advisor_my_events (
    id                   BIGSERIAL PRIMARY KEY,
    user_id              BIGINT NOT NULL,
    event_id             UUID NOT NULL REFERENCES public.events(id) ON DELETE CASCADE,
    joined_note          TEXT,
    claim_reminders_sent JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, event_id)
);

CREATE INDEX IF NOT EXISTS idx_advisor_my_events_event
    ON public.advisor_my_events (event_id);

CREATE TABLE IF NOT EXISTS public.advisor_action_log (
    id            BIGSERIAL PRIMARY KEY,
    actor_user_id BIGINT NOT NULL,
    actor_role    TEXT NOT NULL CHECK (actor_role IN ('public', 'user', 'admin', 'owner')),
    action        TEXT NOT NULL,
    target        TEXT,
    parameters    JSONB NOT NULL DEFAULT '{}'::jsonb,
    before_value  TEXT,
    after_value   TEXT,
    surface       TEXT NOT NULL CHECK (surface IN ('bot', 'web', 'webapp', 'panel')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE public.advisor_action_log
    DROP CONSTRAINT IF EXISTS advisor_action_log_surface_check;
ALTER TABLE public.advisor_action_log
    ADD CONSTRAINT advisor_action_log_surface_check CHECK (surface IN ('bot', 'web', 'webapp', 'panel'));

CREATE INDEX IF NOT EXISTS idx_advisor_action_log_created
    ON public.advisor_action_log (created_at DESC);

CREATE TABLE IF NOT EXISTS public.advisor_settings (
    id                    SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    advisor_enabled       BOOLEAN NOT NULL DEFAULT true,
    daily_brief_hour_dhaka INTEGER NOT NULL DEFAULT 9 CHECK (daily_brief_hour_dhaka >= 0 AND daily_brief_hour_dhaka <= 23),
    free_daily_limit      INTEGER NOT NULL DEFAULT 3 CHECK (free_daily_limit >= 0 AND free_daily_limit <= 1000),
    premium_daily_limit   INTEGER NOT NULL DEFAULT 50 CHECK (premium_daily_limit >= 0 AND premium_daily_limit <= 1000),
    updated_by            BIGINT,
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO public.advisor_settings (id, advisor_enabled, daily_brief_hour_dhaka, free_daily_limit, premium_daily_limit)
VALUES (1, true, 9, 3, 50)
ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS public.advisor_trending_counts (
    question_type   TEXT NOT NULL,
    language_bucket TEXT NOT NULL CHECK (language_bucket IN ('bn', 'en')),
    day_dhaka       DATE NOT NULL,
    answer_count    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (question_type, language_bucket, day_dhaka)
);

CREATE INDEX IF NOT EXISTS idx_advisor_trending_day
    ON public.advisor_trending_counts (day_dhaka DESC);

CREATE TABLE IF NOT EXISTS public.advisor_recommended_pins (
    question_type TEXT PRIMARY KEY,
    pinned        BOOLEAN NOT NULL DEFAULT false,
    hidden        BOOLEAN NOT NULL DEFAULT false,
    sort_order    INTEGER,
    updated_by    BIGINT,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO public.feature_flags (feature, is_free)
VALUES ('bme_advisor', true)
ON CONFLICT (feature) DO NOTHING;
