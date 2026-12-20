-- One row per (source, url, tech name) per UTC day. A post that mentions several
-- techs keeps one row per tech. Remove same-day repeats (keep earliest), then enforce.

DROP INDEX IF EXISTS idx_mentions_source_url_day;

DELETE FROM mentions WHERE id IN (
    SELECT id FROM (
        SELECT id, ROW_NUMBER() OVER (
            PARTITION BY source, url, LOWER(name), ((collected_at AT TIME ZONE 'UTC')::date)
            ORDER BY collected_at, id
        ) AS rn FROM mentions
    ) t WHERE rn > 1
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_mentions_source_url_name_day
    ON mentions (source, url, LOWER(name), ((collected_at AT TIME ZONE 'UTC')::date));
