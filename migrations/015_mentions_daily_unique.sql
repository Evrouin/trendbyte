-- One row per (source, url) per UTC day. Remove same-day repeats (keep earliest), then enforce.

DELETE FROM mentions WHERE id IN (
    SELECT id FROM (
        SELECT id, ROW_NUMBER() OVER (
            PARTITION BY source, url, ((collected_at AT TIME ZONE 'UTC')::date)
            ORDER BY collected_at, id
        ) AS rn FROM mentions
    ) t WHERE rn > 1
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_mentions_source_url_day
    ON mentions (source, url, ((collected_at AT TIME ZONE 'UTC')::date));
