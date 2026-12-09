-- docrag PostgreSQL schema: LZ4 TOAST compression, pg_trgm regex acceleration, and Row-Level Security (RLS)

CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE IF NOT EXISTS documents (
    id             BIGSERIAL PRIMARY KEY,
    path           TEXT UNIQUE NOT NULL,           -- e.g. 'docs/rpi/rp2040/latest/rp2040_p076_100.md'
    category       TEXT NOT NULL DEFAULT 'docs',   -- docs | src | internal | feedback
    vendor         TEXT NOT NULL DEFAULT 'general',
    tool           TEXT NOT NULL DEFAULT 'general',
    version        TEXT NOT NULL DEFAULT 'latest',
    priority       REAL NOT NULL DEFAULT 1.0,
    visibility     TEXT NOT NULL DEFAULT 'public', -- public | private
    allowed_users  TEXT[] NOT NULL DEFAULT '{}',
    allowed_groups TEXT[] NOT NULL DEFAULT '{}',
    sha256         TEXT NOT NULL DEFAULT '',
    title          TEXT NOT NULL DEFAULT '',
    headings       TEXT NOT NULL DEFAULT '',
    body_md        TEXT NOT NULL,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Native LZ4 TOAST compression on body_md (PostgreSQL 14+; ~3-4x smaller on disk, microsecond reads)
DO $$
BEGIN
    EXECUTE 'ALTER TABLE documents ALTER COLUMN body_md SET COMPRESSION lz4';
EXCEPTION WHEN OTHERS THEN
    NULL;
END $$;

CREATE INDEX IF NOT EXISTS idx_documents_taxonomy ON documents (vendor, tool, version, category);
CREATE INDEX IF NOT EXISTS idx_documents_priority ON documents (priority DESC, path);
CREATE INDEX IF NOT EXISTS idx_documents_trgm     ON documents USING gin (body_md gin_trgm_ops);

CREATE TABLE IF NOT EXISTS figures (
    id              BIGSERIAL PRIMARY KEY,
    doc_path        TEXT NOT NULL REFERENCES documents(path) ON DELETE CASCADE,
    fig_name        TEXT NOT NULL,
    caption         TEXT NOT NULL DEFAULT '',
    vlm_description TEXT NOT NULL DEFAULT '',
    vlm_model       TEXT NOT NULL DEFAULT '',
    png_bytes       BYTEA,
    UNIQUE (doc_path, fig_name)
);

-- Row-Level Security (RLS) for per-row read & write permissions
ALTER TABLE documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE documents FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS docs_select_policy ON documents;
CREATE POLICY docs_select_policy ON documents
    FOR SELECT
    USING (
        current_setting('app.role', true) = 'admin'
        OR visibility = 'public'
        OR current_setting('app.user', true) = ANY(allowed_users)
        OR string_to_array(COALESCE(current_setting('app.groups', true), ''), ',') && allowed_groups
    );

DROP POLICY IF EXISTS docs_insert_policy ON documents;
CREATE POLICY docs_insert_policy ON documents
    FOR INSERT
    WITH CHECK (
        current_setting('app.role', true) IN ('admin', 'writer')
        OR (
            COALESCE(current_setting('app.user', true), '') <> ''
            AND path LIKE 'user/' || current_setting('app.user', true) || '/%'
        )
    );

DROP POLICY IF EXISTS docs_update_policy ON documents;
CREATE POLICY docs_update_policy ON documents
    FOR UPDATE
    USING (
        current_setting('app.role', true) IN ('admin', 'writer')
        OR (
            COALESCE(current_setting('app.user', true), '') <> ''
            AND path LIKE 'user/' || current_setting('app.user', true) || '/%'
        )
    );
