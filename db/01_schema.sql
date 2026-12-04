-- =============================================================================
-- Domino's Switzerland — Paid Trial Database Schema (PostgreSQL 16)
-- =============================================================================

-- 1. Watchlist Accounts (10 client-approved public IG/TikTok accounts)
CREATE TABLE IF NOT EXISTS watchlist_accounts (
    id              SERIAL PRIMARY KEY,
    platform        VARCHAR(20) NOT NULL CHECK (platform IN ('instagram', 'tiktok')),
    handle          VARCHAR(100) NOT NULL,
    account_url     TEXT NOT NULL,
    category        VARCHAR(50) NOT NULL, -- e.g. 'competitor', 'dominos_intl', 'food_creator'
    baseline_views  NUMERIC(12, 2) DEFAULT 0,
    baseline_eng    NUMERIC(12, 2) DEFAULT 0,
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (platform, handle)
);

-- 2. Collected Research Posts & Outlier Scores (>= 2.5x baseline)
CREATE TABLE IF NOT EXISTS research_posts (
    id                  SERIAL PRIMARY KEY,
    account_id          INTEGER NOT NULL REFERENCES watchlist_accounts(id) ON DELETE CASCADE,
    external_post_id    VARCHAR(150) NOT NULL,
    post_url            TEXT NOT NULL,
    format              VARCHAR(30) NOT NULL, -- 'static', 'carousel', 'reel', 'tiktok_video'
    caption             TEXT,
    views_count         INTEGER DEFAULT 0,
    likes_count         INTEGER DEFAULT 0,
    comments_count      INTEGER DEFAULT 0,
    shares_count        INTEGER DEFAULT 0,
    engagement_total    INTEGER GENERATED ALWAYS AS (likes_count + comments_count + shares_count) STORED,
    outlier_ratio       NUMERIC(8, 2) DEFAULT 0,
    is_outlier          BOOLEAN NOT NULL DEFAULT FALSE, -- TRUE only when outlier_ratio >= 2.5
    posted_at           TIMESTAMPTZ,
    collected_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (account_id, external_post_id)
);

-- 3. Source-Linked Content Recommendations (Trial target: 5 recommendations)
CREATE TABLE IF NOT EXISTS content_recommendations (
    id                  SERIAL PRIMARY KEY,
    source_post_id      INTEGER REFERENCES research_posts(id) ON DELETE SET NULL,
    source_url          TEXT NOT NULL,
    production_stream   VARCHAR(30) NOT NULL CHECK (production_stream IN ('static_post', 'carousel', 'ai_video', 'employee_video')),
    intended_platform   VARCHAR(20) NOT NULL CHECK (intended_platform IN ('instagram', 'tiktok')),
    target_language     VARCHAR(5) NOT NULL CHECK (target_language IN ('de', 'en', 'fr')),
    idea_summary        TEXT NOT NULL,
    hook                TEXT NOT NULL,
    creative_insight    TEXT NOT NULL,
    creative_brief      TEXT NOT NULL,
    review_status       VARCHAR(30) NOT NULL DEFAULT 'PENDING_REVIEW'
                        CHECK (review_status IN ('PENDING_REVIEW', 'APPROVED', 'CHANGES_REQUESTED', 'REJECTED')),
    reviewer_name       VARCHAR(120),
    reviewer_feedback   TEXT,
    reviewed_at         TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 4. Brand Guardrails (Approved products, prices, promo terms, validity & disclaimers)
-- Strict Rule: Prices/offers/disclaimers MUST come strictly from this table.
CREATE TABLE IF NOT EXISTS brand_guardrails (
    id                  SERIAL PRIMARY KEY,
    product_code        VARCHAR(50) NOT NULL UNIQUE,
    product_name        VARCHAR(150) NOT NULL,
    price_chf           NUMERIC(8, 2),               -- NULL triggers validation block
    promo_terms         TEXT,                        -- Required for promo offers
    valid_from          DATE,
    valid_until         DATE,                        -- Expired date triggers validation block
    disclaimer_en       TEXT,
    disclaimer_fr       TEXT,
    disclaimer_de       TEXT,
    is_active           BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 5. Content Calendar (IG & TikTok adapted plan)
CREATE TABLE IF NOT EXISTS content_calendar (
    id                  SERIAL PRIMARY KEY,
    recommendation_id   INTEGER REFERENCES content_recommendations(id) ON DELETE SET NULL,
    guardrail_id        INTEGER REFERENCES brand_guardrails(id) ON DELETE RESTRICT,
    campaign_name       VARCHAR(120) NOT NULL,
    platform            VARCHAR(20) NOT NULL CHECK (platform IN ('instagram', 'tiktok')),
    format              VARCHAR(30) NOT NULL CHECK (format IN ('static', 'carousel', 'reel', 'tiktok_video')),
    production_stream   VARCHAR(30) NOT NULL CHECK (production_stream IN ('ai_design', 'ai_video', 'employee_video')),
    planned_date        DATE NOT NULL,
    master_language     VARCHAR(5) NOT NULL DEFAULT 'en',
    validation_status   VARCHAR(20) NOT NULL DEFAULT 'PENDING' CHECK (validation_status IN ('PENDING', 'PASSED', 'BLOCKED')),
    validation_errors   JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 6. Content Versions & Multilingual Assets (DE, EN, FR + Editable Sources + Approval Gate)
CREATE TABLE IF NOT EXISTS content_versions (
    id                      SERIAL PRIMARY KEY,
    calendar_id             INTEGER NOT NULL REFERENCES content_calendar(id) ON DELETE CASCADE,
    language                VARCHAR(5) NOT NULL CHECK (language IN ('de', 'en', 'fr')),
    version_number          INTEGER NOT NULL DEFAULT 1,
    caption                 TEXT NOT NULL,
    on_screen_text          JSONB DEFAULT '[]'::jsonb,
    voiceover_script        TEXT,
    editable_source_type    VARCHAR(40) NOT NULL CHECK (editable_source_type IN ('CANVA_DESIGN', 'CREATOMATE_RENDERSCRIPT', 'EMPLOYEE_FILMING_BRIEF')),
    editable_source_ref     TEXT,                    -- Canva design URL/ID or path to RenderScript JSON
    editable_payload_json   JSONB,                   -- Stores RenderScript JSON or Canva autofill payload
    preview_media_url       TEXT,                    -- Exported PNG/MP4 preview URL
    status                  VARCHAR(30) NOT NULL DEFAULT 'PENDING_HUMAN_APPROVAL'
                            CHECK (status IN ('PENDING_HUMAN_APPROVAL', 'REVISION_REQUESTED', 'APPROVED', 'REJECTED', 'SUPERSEDED')),
    is_publishing_ready     BOOLEAN GENERATED ALWAYS AS (status = 'APPROVED') STORED,
    is_published            BOOLEAN NOT NULL DEFAULT FALSE,
    published_at            TIMESTAMPTZ,
    published_by            VARCHAR(120),
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (calendar_id, language, version_number)
);

-- 7. Approval & Revision Audit Log
CREATE TABLE IF NOT EXISTS approval_logs (
    id                  SERIAL PRIMARY KEY,
    content_version_id  INTEGER NOT NULL REFERENCES content_versions(id) ON DELETE CASCADE,
    reviewer_name       VARCHAR(120) NOT NULL,
    reviewer_email      VARCHAR(150),
    action              VARCHAR(30) NOT NULL CHECK (action IN ('APPROVED', 'REJECTED', 'REVISION_REQUESTED', 'UNDO_TO_PENDING')),
    feedback            TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 8. API Usage & Cost Log (Required for Trial handover cost report)
CREATE TABLE IF NOT EXISTS api_usage_logs (
    id                  SERIAL PRIMARY KEY,
    service_name        VARCHAR(50) NOT NULL, -- 'openai', 'apify', 'canva', 'creatomate', 'fal_ai', 'elevenlabs'
    operation           VARCHAR(100) NOT NULL,
    is_mock             BOOLEAN NOT NULL DEFAULT TRUE,
    units_used          NUMERIC(12, 4) DEFAULT 0,
    estimated_cost_usd  NUMERIC(10, 4) DEFAULT 0,
    metadata            JSONB DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 9. OAuth Tokens (Cloud/Supabase-ready persistent store for Canva OAuth2 auto-refresh)
CREATE TABLE IF NOT EXISTS oauth_tokens (
    provider            VARCHAR(50) PRIMARY KEY,
    access_token        TEXT NOT NULL,
    refresh_token       TEXT,
    scope               TEXT,
    expires_at          DOUBLE PRECISION DEFAULT 0,
    raw_json            JSONB DEFAULT '{}'::jsonb,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 10. SMTP Reminder Jobs (Pending Approvals & Approved-but-Unpublished alerts)
CREATE TABLE IF NOT EXISTS reminder_jobs (
    id                  SERIAL PRIMARY KEY,
    recipient_email     VARCHAR(200) NOT NULL,
    reminder_type       VARCHAR(50) NOT NULL CHECK (reminder_type IN ('PENDING_APPROVALS', 'APPROVED_UNPUBLISHED')),
    delay_label         VARCHAR(20) NOT NULL,
    scheduled_for       TIMESTAMPTZ NOT NULL,
    status              VARCHAR(30) NOT NULL DEFAULT 'SCHEDULED'
                        CHECK (status IN ('SCHEDULED', 'SENT', 'FAILED', 'SKIPPED_EMPTY')),
    items_count         INTEGER NOT NULL DEFAULT 0,
    error_message       TEXT,
    sent_at             TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
