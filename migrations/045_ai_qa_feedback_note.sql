-- Migration 045: Optional feedback note on immutable AI Q&A audit logs

ALTER TABLE ai_qa_audit_logs
    ADD COLUMN IF NOT EXISTS feedback_note TEXT;
