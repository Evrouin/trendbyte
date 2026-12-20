-- Model-suggested categories. Suggestions are never applied automatically:
-- they do not touch tech_names.category_id or category_keywords.
CREATE TABLE IF NOT EXISTS category_suggestions (
    tech_id INTEGER PRIMARY KEY REFERENCES tech_names(id) ON DELETE CASCADE,
    category_id INTEGER REFERENCES categories(id),
    confidence REAL,
    model_version INTEGER,
    created_at TIMESTAMPTZ DEFAULT NOW()
);
