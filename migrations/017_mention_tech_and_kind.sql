-- One mention can mention several techs; GitHub rows named after a repo's language
-- are flagged so they are not counted as discussion. Idempotent.

ALTER TABLE mentions ADD COLUMN IF NOT EXISTS kind VARCHAR(20) NOT NULL DEFAULT 'discussion';

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'mentions_kind_check') THEN
        ALTER TABLE mentions
            ADD CONSTRAINT mentions_kind_check CHECK (kind IN ('discussion', 'repo_language'));
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS mention_tech (
    mention_id INTEGER NOT NULL REFERENCES mentions(id) ON DELETE CASCADE,
    tech_id INTEGER NOT NULL REFERENCES tech_names(id),
    confidence REAL NOT NULL DEFAULT 1.0,
    extractor_version VARCHAR(40) NOT NULL,
    PRIMARY KEY (mention_id, tech_id)
);

CREATE INDEX IF NOT EXISTS idx_mention_tech_tech_id ON mention_tech(tech_id);

-- A GitHub row's name is the repo's primary language, not something said about it.
-- Rule: source is github/github_trending AND (the name is an approved alias of a tech
-- in the 'languages' category OR the description does not contain the name).
UPDATE mentions m
SET kind = 'repo_language'
WHERE m.kind = 'discussion'
  AND m.source IN ('github', 'github_trending')
  AND (
      POSITION(LOWER(m.name) IN LOWER(COALESCE(m.description, ''))) = 0
      OR EXISTS (
          SELECT 1
          FROM tech_aliases ta
          JOIN tech_names tn ON tn.id = ta.tech_id
          JOIN categories c ON c.id = tn.category_id
          WHERE ta.alias = LOWER(m.name) AND ta.status = 'approved' AND c.name = 'languages'
      )
  );

-- Link existing mentions to techs by approved alias on the mention name.
INSERT INTO mention_tech (mention_id, tech_id, confidence, extractor_version)
SELECT m.id, ta.tech_id, 1.0, 'alias-backfill-v1'
FROM mentions m
JOIN tech_aliases ta ON ta.alias = LOWER(m.name) AND ta.status = 'approved'
ON CONFLICT DO NOTHING;
