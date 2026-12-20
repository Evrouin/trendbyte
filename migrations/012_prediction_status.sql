-- Quarantine flag for predictions. Rows are marked 'rejected' in 014, after
-- alias review decisions are in place.
ALTER TABLE predictions ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'active';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'predictions_status_check'
    ) THEN
        ALTER TABLE predictions
            ADD CONSTRAINT predictions_status_check
            CHECK (status IN ('active', 'rejected'));
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_predictions_status ON predictions(status);
