-- docrag PostgreSQL schema: LZ4 TOAST compression and pg_trgm regex acceleration.
-- Authentication and authorization are handled outside docrag (one server/DB per user group).

CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE IF NOT EXISTS documents (
    id              BIGSERIAL PRIMARY KEY,
    path            TEXT UNIQUE NOT NULL,           -- e.g. 'docs/rpi/rp2040/v2.1/rp2040_p076_100.md'
    raw_path        TEXT NOT NULL DEFAULT '',       -- e.g. 'raw/rpi/rp2040/v2.1-a1b2c3d4e5f6/rp2040.pdf'
    raw_sha256      TEXT NOT NULL DEFAULT '',
    category        TEXT NOT NULL DEFAULT 'docs',   -- docs | src | internal | feedback
    vendor          TEXT NOT NULL DEFAULT 'general',
    tool            TEXT NOT NULL DEFAULT 'general',
    version         TEXT NOT NULL DEFAULT 'v1.0',
    is_latest       BOOLEAN NOT NULL DEFAULT true,
    priority        REAL NOT NULL DEFAULT 1.0,
    docling_version TEXT NOT NULL DEFAULT '',
    source_url      TEXT NOT NULL DEFAULT '',
    source_version  TEXT NOT NULL DEFAULT '',
    title           TEXT NOT NULL DEFAULT '',
    headings        TEXT NOT NULL DEFAULT '',
    body_md         TEXT NOT NULL,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Native LZ4 TOAST compression on body_md (PostgreSQL 14+; ~3-4x smaller on disk, microsecond reads)
DO $$
BEGIN
    EXECUTE 'ALTER TABLE documents ALTER COLUMN body_md SET COMPRESSION lz4';
EXCEPTION WHEN OTHERS THEN
    NULL;
END $$;

CREATE INDEX IF NOT EXISTS idx_documents_taxonomy ON documents (vendor, tool, version, category);
CREATE INDEX IF NOT EXISTS idx_documents_latest   ON documents (vendor, tool, is_latest);
CREATE INDEX IF NOT EXISTS idx_documents_sha256   ON documents (raw_sha256);
CREATE INDEX IF NOT EXISTS idx_documents_priority ON documents (priority DESC, path);
CREATE INDEX IF NOT EXISTS idx_documents_trgm     ON documents USING gin (body_md gin_trgm_ops);

CREATE TABLE IF NOT EXISTS figures (
    id              BIGSERIAL PRIMARY KEY,
    doc_path        TEXT NOT NULL REFERENCES documents(path) ON DELETE CASCADE,
    fig_name        TEXT NOT NULL,
    caption         TEXT NOT NULL DEFAULT '',
    source_page     INTEGER NOT NULL DEFAULT 0,
    png_bytes       BYTEA NOT NULL,
    UNIQUE (doc_path, fig_name)
);
