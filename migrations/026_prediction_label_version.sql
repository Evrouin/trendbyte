-- Outcome label definition per prediction (NULL = legacy label A "mentions double";
-- 2 = label B "enters the emerging top 10") and the reasons stored when the row was written.
ALTER TABLE predictions ADD COLUMN IF NOT EXISTS label_version SMALLINT;
ALTER TABLE predictions ADD COLUMN IF NOT EXISTS reasons JSONB;
