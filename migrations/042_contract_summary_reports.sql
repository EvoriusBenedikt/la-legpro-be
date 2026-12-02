-- Contract Summary Reports cache & metadata (2026-11-28)

CREATE TABLE IF NOT EXISTS contract_summary_reports (
    id               TEXT PRIMARY KEY,
    report_id        TEXT NOT NULL,
    document_id      TEXT NOT NULL REFERENCES compliance_history(id) ON DELETE CASCADE,
    analysis_version TEXT NOT NULL,
    language         TEXT NOT NULL CHECK (language IN ('id', 'en')),
    status           TEXT NOT NULL DEFAULT 'generating' CHECK (status IN ('generating', 'ready', 'failed')),
    payload_json     JSONB,
    pdf_object_key   TEXT,
    error_message    TEXT,
    created_by       TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_summary_report_cache
    ON contract_summary_reports (document_id, analysis_version, language);

CREATE INDEX IF NOT EXISTS idx_summary_reports_report_doc
    ON contract_summary_reports (report_id, document_id, created_at DESC);
