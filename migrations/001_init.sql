-- Idempotent schema. {{DIM}} is substituted with the configured embedding dimension.
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS documents (
    id           TEXT PRIMARY KEY,
    tenant_id    TEXT        NOT NULL,
    filename     TEXT        NOT NULL,
    content_hash TEXT        NOT NULL,
    status       TEXT        NOT NULL,
    chunk_count  INT         NOT NULL DEFAULT 0,
    error        TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, content_hash)
);
CREATE INDEX IF NOT EXISTS documents_tenant_created_idx ON documents (tenant_id, created_at DESC);

CREATE TABLE IF NOT EXISTS chunks (
    id          TEXT PRIMARY KEY,
    tenant_id   TEXT NOT NULL,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    filename    TEXT NOT NULL,
    ordinal     INT  NOT NULL,
    text        TEXT NOT NULL,
    embedding   vector({{DIM}}) NOT NULL,
    tsv         tsvector GENERATED ALWAYS AS (to_tsvector('english', text)) STORED
);

-- Approximate nearest neighbour search (HNSW, cosine).
CREATE INDEX IF NOT EXISTS chunks_embedding_hnsw
    ON chunks USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64);
-- Full-text search for the keyword half of hybrid retrieval.
CREATE INDEX IF NOT EXISTS chunks_tsv_gin ON chunks USING gin (tsv);
CREATE INDEX IF NOT EXISTS chunks_tenant_doc_idx ON chunks (tenant_id, document_id);

-- Defence in depth: Row-Level Security. When the app connects as a non-owner role
-- and sets `SET app.tenant_id = '...'` per transaction, Postgres itself refuses
-- cross-tenant reads even if a query forgets its WHERE clause.
ALTER TABLE documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE chunks    ENABLE ROW LEVEL SECURITY;
DO $$ BEGIN
    CREATE POLICY tenant_isolation_documents ON documents
        USING (tenant_id = current_setting('app.tenant_id', true));
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    CREATE POLICY tenant_isolation_chunks ON chunks
        USING (tenant_id = current_setting('app.tenant_id', true));
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
