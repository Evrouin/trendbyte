-- Audit trail for decisions made in the review admin. Idempotent.
CREATE TABLE IF NOT EXISTS review_audit (
    id SERIAL PRIMARY KEY,
    at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL,
    detail JSONB
);

CREATE INDEX IF NOT EXISTS idx_review_audit_at ON review_audit(at DESC);
