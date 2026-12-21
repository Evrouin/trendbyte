-- Score components behind a trends row (emergence formula inputs), for the detail breakdown.
ALTER TABLE trends ADD COLUMN IF NOT EXISTS details JSONB;
