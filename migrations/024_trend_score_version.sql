-- Which scoring formula produced a trends row (1 = legacy size score, 2 = emergence score).
ALTER TABLE trends ADD COLUMN IF NOT EXISTS score_version SMALLINT NOT NULL DEFAULT 1;

CREATE INDEX IF NOT EXISTS idx_trends_score_version_calculated_at
    ON trends(score_version, calculated_at);
