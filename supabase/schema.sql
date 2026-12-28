-- supabase/schema.sql
-- Golden-Hour Cybercrime Intake — Persistent Supabase Schema
-- Includes: raw_ingest_events, cybercrime_cases, case_audit_log,
-- applicant_profiles, case_conversations, RLS, append-only triggers,
-- updated_at triggers, private storage bucket, and idempotent migrations.

-- 1. Raw Evidence Ingest (immutable chain-of-custody; no FK so Step 1 writes before AI runs)
CREATE TABLE IF NOT EXISTS public.raw_ingest_events (
    id BIGSERIAL PRIMARY KEY,
    case_id TEXT NOT NULL,
    media_type TEXT NOT NULL CHECK (media_type IN ('audio', 'image', 'text')),
    storage_uri TEXT NOT NULL,
    file_hash TEXT NOT NULL,
    raw_payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_raw_ingest_case_id
    ON public.raw_ingest_events (case_id);
CREATE INDEX IF NOT EXISTS idx_raw_ingest_created_at
    ON public.raw_ingest_events (created_at DESC);

-- 2. Structured Cybercrime Cases (matches app/schemas.py ExtractedCaseRecord 1:1)
CREATE TABLE IF NOT EXISTS public.cybercrime_cases (
    case_id TEXT PRIMARY KEY,
    telegram_chat_id TEXT,
    applicant_name TEXT,
    category TEXT NOT NULL DEFAULT 'other_cybercrime'
        CHECK (category IN (
            'financial_fraud',
            'identity_theft',
            'extortion',
            'unauthorized_access',
            'other_cybercrime'
        )),
    sub_category TEXT,
    incident_timestamp TEXT,        -- ISO-8601 (+05:30 IST); TEXT keeps partial dates non-blocking
    incident_details TEXT NOT NULL DEFAULT '',
    complainant_id_type TEXT,
    complainant_id_uri TEXT,
    bank_wallet_merchant TEXT,
    utr_number TEXT,
    transaction_date TEXT,          -- ISO-8601 (+05:30 IST)
    monetary_loss DOUBLE PRECISION,
    media_uris JSONB NOT NULL DEFAULT '[]'::jsonb,
    file_hashes JSONB NOT NULL DEFAULT '[]'::jsonb,
    suspect_details JSONB NOT NULL DEFAULT '{}'::jsonb,
    detected_language TEXT NOT NULL DEFAULT 'en-IN',
    confidence DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    masked_id_types_found JSONB NOT NULL DEFAULT '[]'::jsonb,
    missing_fields JSONB NOT NULL DEFAULT '[]'::jsonb,
    ncrp_warnings JSONB NOT NULL DEFAULT '[]'::jsonb,
    readiness_score DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'needs_followup'
        CHECK (status IN (
            'needs_followup',
            'awaiting_confirmation',
            'ready_for_handoff',
            'manual_review'
        )),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Idempotent migration for existing deployments
ALTER TABLE public.cybercrime_cases ADD COLUMN IF NOT EXISTS telegram_chat_id TEXT;
ALTER TABLE public.cybercrime_cases ADD COLUMN IF NOT EXISTS applicant_name TEXT;
ALTER TABLE public.cybercrime_cases DROP CONSTRAINT IF EXISTS cybercrime_cases_status_check;
ALTER TABLE public.cybercrime_cases ADD CONSTRAINT cybercrime_cases_status_check
    CHECK (status IN ('needs_followup', 'awaiting_confirmation', 'ready_for_handoff', 'manual_review'));

CREATE INDEX IF NOT EXISTS idx_cases_status
    ON public.cybercrime_cases (status);
CREATE INDEX IF NOT EXISTS idx_cases_category
    ON public.cybercrime_cases (category);
CREATE INDEX IF NOT EXISTS idx_cases_chat_id
    ON public.cybercrime_cases (telegram_chat_id);
CREATE INDEX IF NOT EXISTS idx_cases_updated_at
    ON public.cybercrime_cases (updated_at DESC);

-- 3. Immutable Case Audit Log
CREATE TABLE IF NOT EXISTS public.case_audit_log (
    id BIGSERIAL PRIMARY KEY,
    case_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'pipeline',
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_audit_case_id
    ON public.case_audit_log (case_id);
CREATE INDEX IF NOT EXISTS idx_audit_created_at
    ON public.case_audit_log (created_at DESC);

-- 4. Applicant Profiles (persists name, language & active case per Telegram ID)
CREATE TABLE IF NOT EXISTS public.applicant_profiles (
    telegram_chat_id TEXT PRIMARY KEY,
    applicant_name TEXT,
    preferred_language TEXT NOT NULL DEFAULT 'en-IN',
    active_case_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 5. Dedicated Persistent Case Conversation History
CREATE TABLE IF NOT EXISTS public.case_conversations (
    id BIGSERIAL PRIMARY KEY,
    case_id TEXT NOT NULL,
    telegram_chat_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    message_type TEXT NOT NULL DEFAULT 'text'
        CHECK (message_type IN ('text', 'audio', 'image', 'callback', 'system')),
    content TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_conversations_case_created
    ON public.case_conversations (case_id, created_at);
CREATE INDEX IF NOT EXISTS idx_conversations_chat_id
    ON public.case_conversations (telegram_chat_id);

-- 6. Triggers: append-only enforcement + auto updated_at
CREATE OR REPLACE FUNCTION public.prevent_mutation()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '% is append-only; % is not permitted.', TG_TABLE_NAME, TG_OP;
END;
$$;

CREATE OR REPLACE FUNCTION public.set_updated_at()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_raw_ingest_append_only ON public.raw_ingest_events;
CREATE TRIGGER trg_raw_ingest_append_only
    BEFORE UPDATE OR DELETE ON public.raw_ingest_events
    FOR EACH ROW EXECUTE FUNCTION public.prevent_mutation();

DROP TRIGGER IF EXISTS trg_audit_log_append_only ON public.case_audit_log;
CREATE TRIGGER trg_audit_log_append_only
    BEFORE UPDATE OR DELETE ON public.case_audit_log
    FOR EACH ROW EXECUTE FUNCTION public.prevent_mutation();

DROP TRIGGER IF EXISTS trg_cases_updated_at ON public.cybercrime_cases;
CREATE TRIGGER trg_cases_updated_at
    BEFORE UPDATE ON public.cybercrime_cases
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

DROP TRIGGER IF EXISTS trg_profiles_updated_at ON public.applicant_profiles;
CREATE TRIGGER trg_profiles_updated_at
    BEFORE UPDATE ON public.applicant_profiles
    FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- 7. Row Level Security (RLS)
-- Backend uses SUPABASE_SERVICE_ROLE_KEY (bypasses RLS).
-- Deny all anon / unauthenticated access to protect victim PII & evidence.
ALTER TABLE public.raw_ingest_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.cybercrime_cases ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.case_audit_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.applicant_profiles ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.case_conversations ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON public.raw_ingest_events FROM anon, authenticated;
REVOKE ALL ON public.cybercrime_cases FROM anon, authenticated;
REVOKE ALL ON public.case_audit_log FROM anon, authenticated;
REVOKE ALL ON public.applicant_profiles FROM anon, authenticated;
REVOKE ALL ON public.case_conversations FROM anon, authenticated;

-- 8. Private Storage Bucket for Raw Evidence (matches SUPABASE_BUCKET in .env)
INSERT INTO storage.buckets (id, name, public)
VALUES ('cybercrime-evidence', 'cybercrime-evidence', false)
ON CONFLICT (id) DO NOTHING;
