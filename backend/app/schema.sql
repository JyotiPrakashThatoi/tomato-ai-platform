CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS teams (
    id UUID PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    routing_policy TEXT NOT NULL DEFAULT 'fastest',
    rpm_limit INT NOT NULL DEFAULT 60,
    budget_inr DOUBLE PRECISION NOT NULL DEFAULT 500.0,
    spent_inr DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    token_budget BIGINT NOT NULL DEFAULT 2000000,
    tokens_used BIGINT NOT NULL DEFAULT 0,
    blocked_topics JSONB NOT NULL DEFAULT '[]'::jsonb,
    cache_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    cache_threshold DOUBLE PRECISION NOT NULL DEFAULT 0.92,
    cache_ttl_seconds INT NOT NULL DEFAULT 3600,
    shadow_model TEXT,
    shadow_sample_rate DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    ab_config JSONB,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE teams ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE;

CREATE TABLE IF NOT EXISTS api_keys (
    id UUID PRIMARY KEY,
    team_id UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    key_hash TEXT UNIQUE NOT NULL,
    key_prefix TEXT NOT NULL,
    raw_hint TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT 'default',
    rpm_override INT,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS prompts (
    slug TEXT PRIMARY KEY,
    description TEXT NOT NULL DEFAULT '',
    active_version INT NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS prompt_versions (
    id UUID PRIMARY KEY,
    slug TEXT NOT NULL REFERENCES prompts(slug) ON DELETE CASCADE,
    version INT NOT NULL,
    template TEXT NOT NULL,
    variables JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (slug, version)
);

CREATE TABLE IF NOT EXISTS eval_datasets (
    id UUID PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    cases JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS eval_runs (
    id UUID PRIMARY KEY,
    dataset_id UUID NOT NULL REFERENCES eval_datasets(id) ON DELETE CASCADE,
    prompt_slug TEXT NOT NULL,
    versions JSONB NOT NULL DEFAULT '[]'::jsonb,
    models JSONB NOT NULL DEFAULT '[]'::jsonb,
    status TEXT NOT NULL DEFAULT 'queued',
    summary JSONB,
    results JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS semantic_cache (
    id UUID PRIMARY KEY,
    team_id UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    partition_key TEXT NOT NULL,
    prompt_text TEXT NOT NULL,
    entities_key TEXT NOT NULL DEFAULT '',
    embedding vector(384) NOT NULL,
    response_json JSONB NOT NULL,
    model TEXT NOT NULL,
    provider TEXT NOT NULL,
    hits INT NOT NULL DEFAULT 0,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_semantic_cache_team_exp
    ON semantic_cache (team_id, partition_key, expires_at);

CREATE TABLE IF NOT EXISTS traces (
    id UUID PRIMARY KEY,
    team_id UUID REFERENCES teams(id) ON DELETE SET NULL,
    team_name TEXT,
    api_key_id UUID,
    route TEXT NOT NULL,
    requested_model TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    ab_variant TEXT,
    prompt_tokens INT NOT NULL DEFAULT 0,
    completion_tokens INT NOT NULL DEFAULT 0,
    total_tokens INT NOT NULL DEFAULT 0,
    cost_inr DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    latency_ms DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    gateway_overhead_ms DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    cache_hit BOOLEAN NOT NULL DEFAULT FALSE,
    fallback_used BOOLEAN NOT NULL DEFAULT FALSE,
    chaos_triggered BOOLEAN NOT NULL DEFAULT FALSE,
    pii_redacted_count INT NOT NULL DEFAULT 0,
    schema_repaired BOOLEAN NOT NULL DEFAULT FALSE,
    blocked BOOLEAN NOT NULL DEFAULT FALSE,
    status_code INT NOT NULL DEFAULT 200,
    error_message TEXT,
    request_preview TEXT,
    response_preview TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_traces_created_at ON traces (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_traces_team_created ON traces (team_id, created_at DESC);

CREATE TABLE IF NOT EXISTS shadow_comparisons (
    id UUID PRIMARY KEY,
    trace_id UUID,
    team_id UUID,
    primary_provider TEXT,
    primary_model TEXT,
    shadow_provider TEXT,
    shadow_model TEXT,
    primary_latency_ms DOUBLE PRECISION,
    shadow_latency_ms DOUBLE PRECISION,
    primary_cost_inr DOUBLE PRECISION,
    shadow_cost_inr DOUBLE PRECISION,
    primary_preview TEXT,
    shadow_preview TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    customer_name TEXT NOT NULL,
    customer_phone TEXT NOT NULL,
    item_summary TEXT NOT NULL,
    amount_inr DOUBLE PRECISION NOT NULL,
    status TEXT NOT NULL,
    delivered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    issue_reported TEXT NOT NULL DEFAULT '',
    eligible_for_refund BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS refund_tickets (
    id UUID PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(order_id) ON DELETE CASCADE,
    action TEXT NOT NULL,
    refund_amount_inr DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    reason TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
