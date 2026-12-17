-- Idempotent migration: add 'gemini' to public.error_logs.component CHECK constraint
-- Safe to run multiple times in Supabase SQL Editor.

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
