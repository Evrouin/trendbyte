-- Record which model made a prediction, its inputs, and the eventual label.
ALTER TABLE predictions ADD COLUMN IF NOT EXISTS model_version VARCHAR(60);
ALTER TABLE predictions ADD COLUMN IF NOT EXISTS features JSONB;
ALTER TABLE predictions ADD COLUMN IF NOT EXISTS label SMALLINT;
ALTER TABLE predictions ADD COLUMN IF NOT EXISTS labeled_at TIMESTAMPTZ;
ALTER TABLE predictions ADD COLUMN IF NOT EXISTS tech_id INTEGER REFERENCES tech_names(id);
