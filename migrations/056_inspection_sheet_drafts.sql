-- Add editable Lembar Pemeriksaan draft JSON storage to contract_summary_reports (2026-12-10)

ALTER TABLE contract_summary_reports
    ADD COLUMN IF NOT EXISTS lp_payload_json JSONB;
