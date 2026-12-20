-- Point-in-time daily aggregates per tech. Training reads only from here.
CREATE TABLE IF NOT EXISTS tech_daily_stats (
    tech_id INTEGER NOT NULL REFERENCES tech_names(id),
    day DATE NOT NULL,
    mentions INTEGER NOT NULL,
    discussion_mentions INTEGER NOT NULL,
    sources INTEGER NOT NULL,
    per_source JSONB NOT NULL DEFAULT '{}',
    score_pct_mean REAL,
    score_pct_max REAL,
    max_stars INTEGER,
    sentiment_mean REAL,
    first_seen DATE NOT NULL,
    PRIMARY KEY (tech_id, day)
);

CREATE INDEX IF NOT EXISTS idx_tech_daily_stats_day ON tech_daily_stats(day);
