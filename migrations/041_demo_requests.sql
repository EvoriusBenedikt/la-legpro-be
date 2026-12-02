-- Public landing page demo requests (2026-11-28)

CREATE TABLE IF NOT EXISTS demo_requests (
    id          TEXT PRIMARY KEY,
    full_name   TEXT NOT NULL,
    work_email  TEXT NOT NULL,
    company     TEXT NOT NULL,
    team_size   TEXT NOT NULL,
    ip_address  TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_demo_requests_created_at
    ON demo_requests (created_at DESC);
