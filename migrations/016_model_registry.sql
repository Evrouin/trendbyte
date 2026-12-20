CREATE TABLE IF NOT EXISTS model_registry (
    id SERIAL PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    version INTEGER NOT NULL,
    created_at TIMESTAMPTZ DEFAULT now(),
    metrics JSONB NOT NULL DEFAULT '{}',
    params JSONB NOT NULL DEFAULT '{}',
    artifact BYTEA NOT NULL,
    artifact_format VARCHAR(20) NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT FALSE,
    notes TEXT,
    UNIQUE (name, version)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_model_registry_one_active
    ON model_registry (name) WHERE is_active;
