-- Tag legacy predictions as coming from the rising-star rule and link them to techs.
UPDATE predictions SET model_version = 'rule:rising_stars' WHERE model_version IS NULL;

UPDATE predictions p
SET tech_id = ta.tech_id
FROM tech_aliases ta
WHERE p.tech_id IS NULL AND ta.alias = LOWER(p.name) AND ta.status = 'approved';

CREATE INDEX IF NOT EXISTS idx_predictions_model_version ON predictions (model_version);
