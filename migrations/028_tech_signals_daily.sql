-- Daily adoption signals per tech. value = downloads that day (npm, pypi)
-- or cumulative stargazers at the snapshot (github).
CREATE TABLE IF NOT EXISTS tech_signals_daily (
    tech_id INTEGER NOT NULL REFERENCES tech_names(id) ON DELETE CASCADE,
    day DATE NOT NULL,
    ecosystem VARCHAR(10) NOT NULL CHECK (ecosystem IN ('npm', 'pypi', 'github')),
    value BIGINT NOT NULL,
    PRIMARY KEY (tech_id, day, ecosystem)
);
