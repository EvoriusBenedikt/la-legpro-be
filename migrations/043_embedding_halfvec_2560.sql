-- Migration 043: Switch embedding columns to halfvec(2560) for qwen/qwen3-embedding-4b.
-- Idempotent: safe to re-run on every start.bat launch (no-op once already halfvec(2560)).

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND c.relname = 'chunks'
          AND a.attname = 'embedding'
          AND format_type(a.atttypid, a.atttypmod) <> 'halfvec(2560)'
    ) THEN
        DROP INDEX IF EXISTS idx_chunks_embedding;
        TRUNCATE TABLE chunks;
        ALTER TABLE chunks ALTER COLUMN embedding TYPE halfvec(2560);
    END IF;

    IF EXISTS (
        SELECT 1
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND c.relname = 'chat_attachment_chunks'
          AND a.attname = 'embedding'
          AND format_type(a.atttypid, a.atttypmod) <> 'halfvec(2560)'
    ) THEN
        TRUNCATE TABLE chat_attachment_chunks;
        ALTER TABLE chat_attachment_chunks ALTER COLUMN embedding TYPE halfvec(2560);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_chunks_embedding
    ON chunks USING hnsw (embedding halfvec_cosine_ops);
