-- Reviewed tech -> category labels (P4.1) and approved category keywords.
-- Idempotent. Legacy category_keywords rows are kept (status 'legacy') so this is reversible;
-- only rows with status 'approved' are used for categorization.

ALTER TABLE tech_names ADD COLUMN IF NOT EXISTS category_status VARCHAR(20);
ALTER TABLE tech_names ADD COLUMN IF NOT EXISTS category_reviewed_at TIMESTAMPTZ;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'tech_names_category_status_check') THEN
        ALTER TABLE tech_names
            ADD CONSTRAINT tech_names_category_status_check
            CHECK (category_status IS NULL OR category_status IN ('approved', 'suggested'));
    END IF;
END $$;

ALTER TABLE category_keywords ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'legacy';
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'category_keywords_status_check') THEN
        ALTER TABLE category_keywords
            ADD CONSTRAINT category_keywords_status_check CHECK (status IN ('approved', 'legacy'));
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS idx_category_keywords_status ON category_keywords(status);

INSERT INTO categories (name) VALUES
    ('ai'), ('web'), ('devops'), ('languages'), ('databases'), ('security'),
    ('mobile'), ('gaming'), ('crypto'), ('tools')
ON CONFLICT (name) DO NOTHING;

-- Curated techs beyond the 013 seed, so every category has enough labelled examples.
DROP TABLE IF EXISTS _cat_extra;
CREATE TEMP TABLE _cat_extra (canonical VARCHAR(200), alias VARCHAR(200));
INSERT INTO _cat_extra (canonical, alias) VALUES
    ('OWASP', 'owasp'),
    ('Metasploit', 'metasploit'),
    ('Nmap', 'nmap'),
    ('Burp Suite', 'burp suite'),
    ('Burp Suite', 'burpsuite'),
    ('Wireshark', 'wireshark'),
    ('SAML', 'saml'),
    ('TLS', 'tls'),
    ('Snyk', 'snyk'),
    ('Trivy', 'trivy'),
    ('Android', 'android'),
    ('iOS', 'ios'),
    ('Xcode', 'xcode'),
    ('Expo', 'expo'),
    ('Ionic', 'ionic'),
    ('SwiftUI', 'swiftui'),
    ('Jetpack Compose', 'jetpack compose'),
    ('Unreal Engine', 'unreal engine'),
    ('Pygame', 'pygame'),
    ('Bevy', 'bevy'),
    ('Roblox', 'roblox'),
    ('Minecraft', 'minecraft'),
    ('Solidity', 'solidity'),
    ('Web3', 'web3'),
    ('Dogecoin', 'dogecoin'),
    ('Hardhat', 'hardhat'),
    ('Uniswap', 'uniswap'),
    ('Cardano', 'cardano');

INSERT INTO tech_names (canonical_name)
SELECT DISTINCT e.canonical FROM _cat_extra e
WHERE NOT EXISTS (SELECT 1 FROM tech_names t WHERE LOWER(t.canonical_name) = LOWER(e.canonical))
ON CONFLICT (canonical_name) DO NOTHING;

-- Approve these aliases unless a reviewer already rejected them or they belong to another tech.
INSERT INTO tech_aliases (tech_id, alias, source, status, reviewed_at)
SELECT DISTINCT ON (e.alias) t.id, e.alias, 'category_review', 'approved', NOW()
FROM _cat_extra e
JOIN tech_names t ON LOWER(t.canonical_name) = LOWER(e.canonical)
ORDER BY e.alias, t.id
ON CONFLICT (alias) DO UPDATE
SET status = 'approved', reviewed_at = COALESCE(tech_aliases.reviewed_at, NOW())
WHERE tech_aliases.status = 'candidate' AND tech_aliases.tech_id = EXCLUDED.tech_id;

DROP TABLE _cat_extra;

-- Reviewed mapping: one explicit UPDATE per category.

UPDATE tech_names SET
    category_id = (SELECT id FROM categories WHERE name = 'languages'),
    category_status = 'approved',
    category_reviewed_at = COALESCE(category_reviewed_at, NOW())
WHERE LOWER(canonical_name) IN ('python', 'javascript', 'typescript', 'rust', 'go', 'java',
    'kotlin', 'swift', 'ruby', 'elixir', 'zig', 'haskell',
    'ocaml', 'gleam', 'mojo', 'lua', 'perl', 'php',
    'scala', 'clojure', 'erlang', 'dart', 'julia', 'fortran',
    'c', 'c++', 'c#', 'r', 'assembly');

UPDATE tech_names SET
    category_id = (SELECT id FROM categories WHERE name = 'ai'),
    category_status = 'approved',
    category_reviewed_at = COALESCE(category_reviewed_at, NOW())
WHERE LOWER(canonical_name) IN ('anthropic', 'chatgpt', 'claude', 'copilot', 'cursor', 'deepseek',
    'gemini', 'gpt', 'gpt-4', 'gpt-5', 'groq', 'hugging face',
    'keras', 'langchain', 'llama', 'llamaindex', 'midjourney', 'mistral',
    'ollama', 'openai', 'perplexity', 'pytorch', 'scikit-learn', 'stable diffusion',
    'tensorflow', 'transformers', 'numpy', 'pandas');

UPDATE tech_names SET
    category_id = (SELECT id FROM categories WHERE name = 'web'),
    category_status = 'approved',
    category_reviewed_at = COALESCE(category_reviewed_at, NOW())
WHERE LOWER(canonical_name) IN ('angular', 'astro', 'bootstrap', 'css', 'html', 'htmx',
    'express', 'fastapi', 'flask', 'django', 'fiber', 'gin',
    'hono', 'laravel', 'nestjs', 'next.js', 'nuxt', 'nuxtjs',
    'qwik', 'rails', 'react', 'remix', 'rocket', 'solid',
    'svelte', 'tailwind', 'vue', 'phoenix', 'actix', 'axum',
    'spring', 'celery', 'node.js', 'deno', 'bun', 'rest',
    'graphql', 'grpc', 'websocket', 'webassembly');

UPDATE tech_names SET
    category_id = (SELECT id FROM categories WHERE name = 'devops'),
    category_status = 'approved',
    category_reviewed_at = COALESCE(category_reviewed_at, NOW())
WHERE LOWER(canonical_name) IN ('aws', 'azure', 'gcp', 'docker', 'kubernetes', 'terraform',
    'ansible', 'jenkins', 'github', 'gitlab', 'grafana', 'prometheus',
    'datadog', 'sentry', 'pulumi', 'vagrant', 'linux', 'debian',
    'fedora', 'ubuntu', 'nixos', 'nix', 'alpine', 'airflow',
    'rabbitmq', 'kafka', 'vercel', 'netlify', 'cloudflare', 'fly.io',
    'railway', 'caddy', 'nginx');

UPDATE tech_names SET
    category_id = (SELECT id FROM categories WHERE name = 'databases'),
    category_status = 'approved',
    category_reviewed_at = COALESCE(category_reviewed_at, NOW())
WHERE LOWER(canonical_name) IN ('postgresql', 'mysql', 'mongodb', 'redis', 'sqlite', 'sql',
    'clickhouse', 'duckdb', 'elasticsearch', 'cassandra', 'supabase', 'neon',
    'turso', 'planetscale', 'sqlalchemy', 'prisma', 'drizzle', 'typeorm');

UPDATE tech_names SET
    category_id = (SELECT id FROM categories WHERE name = 'security'),
    category_status = 'approved',
    category_reviewed_at = COALESCE(category_reviewed_at, NOW())
WHERE LOWER(canonical_name) IN ('jwt', 'oauth', 'owasp', 'metasploit', 'nmap', 'burp suite',
    'wireshark', 'saml', 'tls', 'snyk', 'trivy');

UPDATE tech_names SET
    category_id = (SELECT id FROM categories WHERE name = 'mobile'),
    category_status = 'approved',
    category_reviewed_at = COALESCE(category_reviewed_at, NOW())
WHERE LOWER(canonical_name) IN ('flutter', 'react native', 'android', 'ios', 'xcode', 'expo',
    'ionic', 'swiftui', 'jetpack compose');

UPDATE tech_names SET
    category_id = (SELECT id FROM categories WHERE name = 'gaming'),
    category_status = 'approved',
    category_reviewed_at = COALESCE(category_reviewed_at, NOW())
WHERE LOWER(canonical_name) IN ('unity', 'godot', 'unreal', 'unreal engine', 'pygame', 'bevy',
    'roblox', 'minecraft');

UPDATE tech_names SET
    category_id = (SELECT id FROM categories WHERE name = 'crypto'),
    category_status = 'approved',
    category_reviewed_at = COALESCE(category_reviewed_at, NOW())
WHERE LOWER(canonical_name) IN ('bitcoin', 'ethereum', 'solana', 'blockchain', 'solidity', 'web3',
    'dogecoin', 'hardhat', 'uniswap', 'cardano');

UPDATE tech_names SET
    category_id = (SELECT id FROM categories WHERE name = 'tools'),
    category_status = 'approved',
    category_reviewed_at = COALESCE(category_reviewed_at, NOW())
WHERE LOWER(canonical_name) IN ('git', 'vs code', 'vim', 'neovim', 'emacs', 'notion',
    'obsidian', 'figma', 'raycast', 'blender', 'windows', 'macos',
    'npm', 'pnpm', 'yarn', 'electron', 'tauri', 'webpack',
    'vite', 'rollup', 'esbuild', 'turbopack');

-- Approved keywords: canonical names and approved aliases of reviewed techs.
INSERT INTO category_keywords (category_id, keyword, status)
SELECT t.category_id, LOWER(t.canonical_name), 'approved'
FROM tech_names t
WHERE t.category_status = 'approved' AND t.category_id IS NOT NULL
ON CONFLICT (category_id, keyword) DO UPDATE SET status = 'approved';

INSERT INTO category_keywords (category_id, keyword, status)
SELECT t.category_id, ta.alias, 'approved'
FROM tech_names t
JOIN tech_aliases ta ON ta.tech_id = t.id AND ta.status = 'approved'
WHERE t.category_status = 'approved' AND t.category_id IS NOT NULL
ON CONFLICT (category_id, keyword) DO UPDATE SET status = 'approved';
