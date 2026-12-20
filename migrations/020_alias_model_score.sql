-- Is-tech classifier output for catalog aliases. Scores are advisory; status
-- changes by the model only ever move 'candidate' rows and are noted in review_note.
ALTER TABLE tech_aliases ADD COLUMN IF NOT EXISTS model_score REAL;
ALTER TABLE tech_aliases ADD COLUMN IF NOT EXISTS scored_at TIMESTAMPTZ;
ALTER TABLE tech_aliases ADD COLUMN IF NOT EXISTS score_version VARCHAR(40);
ALTER TABLE tech_aliases ADD COLUMN IF NOT EXISTS review_note TEXT;

CREATE INDEX IF NOT EXISTS idx_tech_aliases_model_score ON tech_aliases(model_score)
    WHERE status = 'candidate';
