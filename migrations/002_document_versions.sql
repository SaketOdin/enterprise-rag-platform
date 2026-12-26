-- Document versions. Runs on every start, so each statement must be safe to repeat.
ALTER TABLE documents ADD COLUMN IF NOT EXISTS family_id  TEXT;
ALTER TABLE documents ADD COLUMN IF NOT EXISTS version    INT NOT NULL DEFAULT 1;
ALTER TABLE documents ADD COLUMN IF NOT EXISTS is_current BOOLEAN;
ALTER TABLE chunks    ADD COLUMN IF NOT EXISTS is_current BOOLEAN NOT NULL DEFAULT true;

-- Existing documents become version 1 of their own family. Whatever was searchable stays so.
UPDATE documents SET family_id = id WHERE family_id IS NULL;
UPDATE documents d
    SET is_current = (d.status = 'ready' OR EXISTS (SELECT 1 FROM chunks c WHERE c.document_id = d.id))
    WHERE is_current IS NULL;
ALTER TABLE documents ALTER COLUMN family_id  SET NOT NULL;
ALTER TABLE documents ALTER COLUMN is_current SET DEFAULT false;
ALTER TABLE documents ALTER COLUMN is_current SET NOT NULL;

-- The same content may now appear twice: a later version can go back to earlier text.
ALTER TABLE documents DROP CONSTRAINT IF EXISTS documents_tenant_id_content_hash_key;
CREATE INDEX IF NOT EXISTS documents_tenant_hash_idx     ON documents (tenant_id, content_hash);
CREATE INDEX IF NOT EXISTS documents_tenant_filename_idx ON documents (tenant_id, filename);
CREATE UNIQUE INDEX IF NOT EXISTS documents_family_version_idx
    ON documents (tenant_id, family_id, version);
CREATE UNIQUE INDEX IF NOT EXISTS documents_one_current_idx
    ON documents (tenant_id, family_id) WHERE is_current;

-- Approximate nearest neighbour search (HNSW, cosine) over current versions only. With a full
-- index, near-identical old versions would use up the candidates before the filter runs.
DROP INDEX IF EXISTS chunks_embedding_hnsw;
CREATE INDEX IF NOT EXISTS chunks_current_embedding_hnsw
    ON chunks USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)
    WHERE is_current;
