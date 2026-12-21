-- Feed provenance: which feed (subreddit, tag, topic...) produced each mention.
-- New feeds warm up for 28 days before they count in tech_daily_stats, so switching a
-- feed on never looks like an emergence spike. Existing rows belong to "<source>:legacy"
-- and the general feeds registered below, which are never treated as new.

ALTER TABLE mentions ADD COLUMN IF NOT EXISTS feed VARCHAR(80);

CREATE TABLE IF NOT EXISTS feeds (
    feed            VARCHAR(80) PRIMARY KEY,
    source          VARCHAR(40) NOT NULL,
    started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    backfilled_from DATE
);

-- Legacy feed per source: started at the earliest mention of that source.
INSERT INTO feeds (feed, source, started_at)
SELECT source || ':legacy', source, MIN(collected_at) FROM mentions GROUP BY source
ON CONFLICT (feed) DO NOTHING;

UPDATE mentions SET feed = source || ':legacy' WHERE feed IS NULL;

-- General feeds that existed before this migration. They were collected under the
-- source's history, so they start with the source (or at the epoch when it has none).
INSERT INTO feeds (feed, source, started_at)
SELECT g.feed, g.source, COALESCE(
    (SELECT MIN(collected_at) FROM mentions m WHERE m.source = g.source),
    TIMESTAMPTZ '1970-01-01 00:00:00+00')
FROM (VALUES
    ('reddit:programming', 'reddit'), ('reddit:webdev', 'reddit'),
    ('reddit:machinelearning', 'reddit'), ('reddit:localllama', 'reddit'),
    ('reddit:database', 'reddit'), ('reddit:devops', 'reddit'),
    ('hackernews:front', 'hackernews'),
    ('devto:top', 'devto'),
    ('stackoverflow:hot', 'stackoverflow'),
    ('lobsters:hottest', 'lobsters'),
    ('github:new', 'github'),
    ('github_trending:daily', 'github_trending'),
    ('mastodon:mastodon.social', 'mastodon'), ('mastodon:fosstodon.org', 'mastodon'),
    ('mastodon:hachyderm.io', 'mastodon')
) AS g(feed, source)
ON CONFLICT (feed) DO NOTHING;

-- Collectors without a named feed (feed NULL) are written as "<source>:default".
INSERT INTO feeds (feed, source, started_at)
SELECT s || ':default', s, TIMESTAMPTZ '1970-01-01 00:00:00+00'
FROM unnest(ARRAY['arxiv']) AS s
ON CONFLICT (feed) DO NOTHING;

CREATE INDEX IF NOT EXISTS idx_mentions_feed ON mentions (feed);
