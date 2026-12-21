-- Move trend rows whose name has no approved alias into trends_archive (reversible: the rows
-- are copied intact, with the reason and time). Idempotent: the move is one statement and a
-- second run finds nothing left to move. Names are matched like the API does, LOWER(name).

-- Same columns as trends. LIKE without DEFAULTS keeps the archived id from sharing trends' sequence.
CREATE TABLE IF NOT EXISTS trends_archive (LIKE trends);
ALTER TABLE trends_archive ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
ALTER TABLE trends_archive ADD COLUMN IF NOT EXISTS archive_reason TEXT;

CREATE INDEX IF NOT EXISTS idx_trends_archive_name_lower ON trends_archive (LOWER(name));

WITH moved AS (
    DELETE FROM trends t
    WHERE NOT EXISTS (
        SELECT 1 FROM tech_aliases ta
        WHERE ta.alias = LOWER(t.name) AND ta.status = 'approved'
    )
    RETURNING t.id, t.name, t.mentions, t.growth_pct, t.score, t.sources, t.top_url,
              t.calculated_at, t.score_version, t.details
)
INSERT INTO trends_archive (id, name, mentions, growth_pct, score, sources, top_url,
                            calculated_at, score_version, details, archive_reason)
SELECT id, name, mentions, growth_pct, score, sources, top_url,
       calculated_at, score_version, details, 'no approved alias'
FROM moved;
