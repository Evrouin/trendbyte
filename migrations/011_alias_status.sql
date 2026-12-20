-- Review status for catalog aliases. Only 'approved' aliases count as valid tech names.
ALTER TABLE tech_aliases ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'approved';
ALTER TABLE tech_aliases ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'tech_aliases_status_check'
    ) THEN
        ALTER TABLE tech_aliases
            ADD CONSTRAINT tech_aliases_status_check
            CHECK (status IN ('candidate', 'approved', 'rejected'));
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_tech_aliases_status ON tech_aliases(status);

-- Auto-generated sources are unreviewed. Rows that already have a review stamp
-- or a non-default status are left alone, so re-running never undoes a review.
UPDATE tech_aliases
SET status = 'candidate'
WHERE source IN ('discovered', 'stackshare', 'learned')
  AND status = 'approved'
  AND reviewed_at IS NULL;
