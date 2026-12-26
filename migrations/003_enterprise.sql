-- Permissions, page numbers, activity records and sync state. Safe to repeat on every start.
ALTER TABLE documents ADD COLUMN IF NOT EXISTS allowed_groups TEXT[] NOT NULL DEFAULT '{everyone}';
ALTER TABLE documents ADD COLUMN IF NOT EXISTS warning        TEXT;
ALTER TABLE chunks    ADD COLUMN IF NOT EXISTS allowed_groups TEXT[] NOT NULL DEFAULT '{everyone}';
ALTER TABLE chunks    ADD COLUMN IF NOT EXISTS location       TEXT   NOT NULL DEFAULT '';

-- Who did what. The app only ever adds rows, and removes them after the retention period.
CREATE TABLE IF NOT EXISTS audit_events (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id   TEXT        NOT NULL,
    at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    user_id     TEXT        NOT NULL,
    action      TEXT        NOT NULL,
    document_id TEXT,
    detail      JSONB       NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS audit_events_tenant_idx ON audit_events (tenant_id, id DESC);

-- One row per question: what it cost and whether it helped.
CREATE TABLE IF NOT EXISTS query_log (
    id           TEXT PRIMARY KEY,
    tenant_id    TEXT             NOT NULL,
    user_id      TEXT             NOT NULL,
    at           TIMESTAMPTZ      NOT NULL DEFAULT now(),
    question     TEXT             NOT NULL,
    answer       TEXT             NOT NULL DEFAULT '',
    document_ids TEXT[]           NOT NULL DEFAULT '{}',
    model        TEXT             NOT NULL,
    cached       BOOLEAN          NOT NULL DEFAULT false,
    tokens_in    INT              NOT NULL DEFAULT 0,
    tokens_out   INT              NOT NULL DEFAULT 0,
    cost_usd     DOUBLE PRECISION NOT NULL DEFAULT 0,
    latency_ms   INT              NOT NULL DEFAULT 0,
    helpful      BOOLEAN,
    comment      TEXT
);
CREATE INDEX IF NOT EXISTS query_log_tenant_idx ON query_log (tenant_id, at DESC);

-- Which outside file became which document.
CREATE TABLE IF NOT EXISTS sync_items (
    tenant_id   TEXT NOT NULL,
    source      TEXT NOT NULL,
    external_id TEXT NOT NULL,
    revision    TEXT NOT NULL,
    document_id TEXT NOT NULL,
    allowed_groups TEXT[] NOT NULL,
    PRIMARY KEY (tenant_id, source, external_id)
);

-- Same Row-Level Security as the other tables (see 001_init.sql for when it applies).
DO $$ DECLARE t TEXT; BEGIN
    FOREACH t IN ARRAY ARRAY['audit_events', 'query_log', 'sync_items'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
        BEGIN
            EXECUTE format('CREATE POLICY tenant_isolation_%s ON %I
                USING (tenant_id = current_setting(''app.tenant_id'', true))', t, t);
        EXCEPTION WHEN duplicate_object THEN NULL; END;
    END LOOP;
END $$;
