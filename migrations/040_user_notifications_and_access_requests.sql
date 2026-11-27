-- Persistent user notifications inbox & document/workspace access requests (2026-11-27)

CREATE TABLE IF NOT EXISTS access_requests (
    id             TEXT PRIMARY KEY,
    target_type    TEXT NOT NULL CHECK (target_type IN ('document', 'workspace')),
    target_id      TEXT NOT NULL,
    target_title   TEXT,
    requester_id   TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    reason         TEXT NOT NULL,
    requested_role TEXT NOT NULL DEFAULT 'editor',
    granted_role   TEXT,
    status         TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'denied')),
    reviewer_id    TEXT REFERENCES users(id) ON DELETE SET NULL,
    reviewed_at    TIMESTAMPTZ,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_access_requests_target
    ON access_requests (target_type, target_id, status);

CREATE INDEX IF NOT EXISTS idx_access_requests_requester
    ON access_requests (requester_id, created_at DESC);

CREATE TABLE IF NOT EXISTS user_notifications (
    id            TEXT PRIMARY KEY,
    recipient_id  TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    actor_id      TEXT REFERENCES users(id) ON DELETE SET NULL,
    kind          TEXT NOT NULL DEFAULT 'info',
    event_type    TEXT NOT NULL,
    title         TEXT NOT NULL,
    description   TEXT,
    target_type   TEXT,
    target_id     TEXT,
    request_id    TEXT REFERENCES access_requests(id) ON DELETE SET NULL,
    metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_read       BOOLEAN NOT NULL DEFAULT false,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_user_notifications_recipient
    ON user_notifications (recipient_id, is_read, created_at DESC);
