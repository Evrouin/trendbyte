-- Expand the security, gaming and crypto catalog and merge the duplicate Unreal tech.
-- Idempotent. Never overwrites reviewed categories, rejected aliases or aliases owned by another tech.
-- Category choices: Three.js (3D rendering library) is 'web'; game engines and game libraries
-- (including Babylon.js and Phaser) are 'gaming'. Tailscale is skipped (no consistent category).

-- 1. Merge the duplicate 'unreal' tech into 'Unreal Engine'.
DO $$
DECLARE
    keep_id INTEGER;
    dup_id INTEGER;
BEGIN
    SELECT id INTO keep_id FROM tech_names WHERE LOWER(canonical_name) = 'unreal engine';
    SELECT id INTO dup_id FROM tech_names WHERE LOWER(canonical_name) = 'unreal';
    IF dup_id IS NULL THEN
        RETURN;
    END IF;
    IF keep_id IS NULL THEN
        UPDATE tech_names SET canonical_name = 'Unreal Engine' WHERE id = dup_id;
        RETURN;
    END IF;

    UPDATE tech_aliases SET tech_id = keep_id WHERE tech_id = dup_id;

    INSERT INTO mention_tech (mention_id, tech_id, confidence, extractor_version)
    SELECT mention_id, keep_id, confidence, extractor_version FROM mention_tech WHERE tech_id = dup_id
    ON CONFLICT (mention_id, tech_id) DO UPDATE
    SET confidence = GREATEST(mention_tech.confidence, EXCLUDED.confidence);
    DELETE FROM mention_tech WHERE tech_id = dup_id;

    INSERT INTO tech_daily_stats (tech_id, day, mentions, discussion_mentions, sources, per_source,
        score_pct_mean, score_pct_max, max_stars, sentiment_mean, first_seen)
    SELECT keep_id, d.day, d.mentions, d.discussion_mentions, d.sources, d.per_source,
        d.score_pct_mean, d.score_pct_max, d.max_stars, d.sentiment_mean, d.first_seen
    FROM tech_daily_stats d WHERE d.tech_id = dup_id
    ON CONFLICT (tech_id, day) DO UPDATE SET
        mentions = tech_daily_stats.mentions + EXCLUDED.mentions,
        discussion_mentions = tech_daily_stats.discussion_mentions + EXCLUDED.discussion_mentions,
        per_source = (
            SELECT COALESCE(jsonb_object_agg(k, v), '{}'::jsonb) FROM (
                SELECT k, SUM(v::numeric)::bigint AS v FROM (
                    SELECT key AS k, value AS v FROM jsonb_each_text(tech_daily_stats.per_source)
                    UNION ALL
                    SELECT key, value FROM jsonb_each_text(EXCLUDED.per_source)
                ) u GROUP BY k
            ) s
        ),
        sources = (
            SELECT COUNT(DISTINCT k) FROM (
                SELECT key AS k FROM jsonb_each_text(tech_daily_stats.per_source)
                UNION ALL
                SELECT key FROM jsonb_each_text(EXCLUDED.per_source)
            ) u
        ),
        score_pct_mean = CASE
            WHEN tech_daily_stats.score_pct_mean IS NULL THEN EXCLUDED.score_pct_mean
            WHEN EXCLUDED.score_pct_mean IS NULL THEN tech_daily_stats.score_pct_mean
            ELSE (tech_daily_stats.score_pct_mean * tech_daily_stats.mentions
                  + EXCLUDED.score_pct_mean * EXCLUDED.mentions)
                 / NULLIF(tech_daily_stats.mentions + EXCLUDED.mentions, 0)
        END,
        score_pct_max = GREATEST(tech_daily_stats.score_pct_max, EXCLUDED.score_pct_max),
        max_stars = GREATEST(tech_daily_stats.max_stars, EXCLUDED.max_stars),
        sentiment_mean = COALESCE((tech_daily_stats.sentiment_mean + EXCLUDED.sentiment_mean) / 2,
                                  tech_daily_stats.sentiment_mean, EXCLUDED.sentiment_mean),
        first_seen = LEAST(tech_daily_stats.first_seen, EXCLUDED.first_seen);
    DELETE FROM tech_daily_stats WHERE tech_id = dup_id;

    UPDATE predictions SET tech_id = keep_id WHERE tech_id = dup_id;

    INSERT INTO tech_signals_daily (tech_id, day, ecosystem, value)
    SELECT keep_id, day, ecosystem, value FROM tech_signals_daily WHERE tech_id = dup_id
    ON CONFLICT (tech_id, day, ecosystem) DO UPDATE
    SET value = GREATEST(tech_signals_daily.value, EXCLUDED.value);
    DELETE FROM tech_signals_daily WHERE tech_id = dup_id;

    INSERT INTO category_suggestions (tech_id, category_id, confidence, model_version, created_at)
    SELECT keep_id, category_id, confidence, model_version, created_at
    FROM category_suggestions WHERE tech_id = dup_id
    ON CONFLICT (tech_id) DO NOTHING;
    DELETE FROM category_suggestions WHERE tech_id = dup_id;

    INSERT INTO tech_packages (tech_id, ecosystem, package)
    SELECT keep_id, ecosystem, package FROM tech_packages WHERE tech_id = dup_id
    ON CONFLICT (tech_id, ecosystem) DO NOTHING;
    DELETE FROM tech_packages WHERE tech_id = dup_id;

    DELETE FROM tech_names WHERE id = dup_id;
END $$;

-- 2. New techs and aliases.
DROP TABLE IF EXISTS _niche;
CREATE TEMP TABLE _niche (category VARCHAR(50), canonical VARCHAR(200), alias VARCHAR(200));
INSERT INTO _niche (category, canonical, alias) VALUES
    ('security', 'Semgrep', 'semgrep'),
    ('security', 'CodeQL', 'codeql'),
    ('security', 'Keycloak', 'keycloak'),
    ('security', 'WebAuthn', 'webauthn'),
    ('security', 'WebAuthn', 'passkeys'),
    ('security', 'WebAuthn', 'passkey'),
    ('security', 'Sigstore', 'sigstore'),
    ('security', 'Cosign', 'cosign'),
    ('security', 'HashiCorp Vault', 'hashicorp vault'),
    ('security', 'Let''s Encrypt', 'let''s encrypt'),
    ('security', 'Let''s Encrypt', 'letsencrypt'),
    ('security', 'OpenSSL', 'openssl'),
    ('security', 'WireGuard', 'wireguard'),
    ('security', 'Falco', 'falco'),
    ('security', 'Wazuh', 'wazuh'),
    ('security', 'OWASP ZAP', 'owasp zap'),
    ('security', 'OWASP ZAP', 'zaproxy'),
    ('security', 'Ghidra', 'ghidra'),
    ('security', 'Suricata', 'suricata'),
    ('security', 'Dependabot', 'dependabot'),
    ('security', 'Kali Linux', 'kali linux'),
    ('security', 'Hashcat', 'hashcat'),
    ('security', 'Bitwarden', 'bitwarden'),
    ('security', 'Zeek', 'zeek'),
    ('security', 'Gitleaks', 'gitleaks'),
    ('gaming', 'Unreal Engine', 'unreal'),
    ('gaming', 'Unreal Engine', 'unreal engine'),
    ('gaming', 'Unreal Engine', 'ue5'),
    ('gaming', 'Unreal Engine', 'ue4'),
    ('gaming', 'Godot', 'godot engine'),
    ('gaming', 'Godot', 'godotengine'),
    ('gaming', 'raylib', 'raylib'),
    ('gaming', 'Vulkan', 'vulkan'),
    ('gaming', 'OpenGL', 'opengl'),
    ('gaming', 'GameMaker', 'gamemaker'),
    ('gaming', 'GameMaker', 'gamemaker studio'),
    ('gaming', 'Defold', 'defold'),
    ('gaming', 'MonoGame', 'monogame'),
    ('gaming', 'Phaser', 'phaser'),
    ('gaming', 'Babylon.js', 'babylon.js'),
    ('gaming', 'Babylon.js', 'babylonjs'),
    ('gaming', 'CryEngine', 'cryengine'),
    ('gaming', 'O3DE', 'o3de'),
    ('gaming', 'Stride Engine', 'stride engine'),
    ('gaming', 'Stride Engine', 'stride3d'),
    ('gaming', 'Love2D', 'love2d'),
    ('gaming', 'Love2D', 'löve2d'),
    ('gaming', 'Love2D', 'löve'),
    ('gaming', 'PICO-8', 'pico-8'),
    ('gaming', 'PICO-8', 'pico8'),
    ('gaming', 'Steamworks', 'steamworks'),
    ('gaming', 'Aseprite', 'aseprite'),
    ('gaming', 'Tiled', 'tiled map editor'),
    ('gaming', 'FMOD', 'fmod'),
    ('gaming', 'Wwise', 'wwise'),
    ('gaming', 'libGDX', 'libgdx'),
    ('gaming', 'Dear ImGui', 'dear imgui'),
    ('gaming', 'Dear ImGui', 'imgui'),
    ('gaming', 'Ren''Py', 'ren''py'),
    ('gaming', 'Ren''Py', 'renpy'),
    ('gaming', 'Panda3D', 'panda3d'),
    ('web', 'Three.js', 'three.js'),
    ('web', 'Three.js', 'threejs'),
    ('crypto', 'ethers.js', 'ethers.js'),
    ('crypto', 'ethers.js', 'ethersjs'),
    ('crypto', 'viem', 'viem'),
    ('crypto', 'wagmi', 'wagmi'),
    ('crypto', 'foundry-rs', 'foundry-rs'),
    ('crypto', 'Anchor Framework', 'anchor-lang'),
    ('crypto', 'Anchor Framework', 'anchor framework'),
    ('crypto', 'Truffle Suite', 'truffle suite'),
    ('crypto', 'Truffle Suite', 'trufflesuite'),
    ('crypto', 'OpenZeppelin', 'openzeppelin'),
    ('crypto', 'Chainlink', 'chainlink'),
    ('crypto', 'Lightning Network', 'lightning network'),
    ('crypto', 'Bitcoin Core', 'bitcoin core'),
    ('crypto', 'Bitcoin Core', 'bitcoind'),
    ('crypto', 'IPFS', 'ipfs'),
    ('crypto', 'Arbitrum', 'arbitrum'),
    ('crypto', 'zkSync', 'zksync'),
    ('crypto', 'Starknet', 'starknet'),
    ('crypto', 'Vyper', 'vyper'),
    ('crypto', 'Hyperledger Fabric', 'hyperledger fabric'),
    ('crypto', 'Cosmos SDK', 'cosmos sdk'),
    ('crypto', 'Cosmos SDK', 'cosmos-sdk'),
    ('crypto', 'MetaMask', 'metamask'),
    ('crypto', 'Polkadot', 'polkadot'),
    ('crypto', 'Aave', 'aave'),
    ('crypto', 'Monero', 'monero'),
    ('crypto', 'Litecoin', 'litecoin');

INSERT INTO tech_names (canonical_name, ambiguous)
SELECT DISTINCT n.canonical, (n.canonical = 'Falco') FROM _niche n
WHERE NOT EXISTS (SELECT 1 FROM tech_names t WHERE LOWER(t.canonical_name) = LOWER(n.canonical))
ON CONFLICT (canonical_name) DO NOTHING;

-- Approved aliases. An alias that already exists keeps its owner and status
-- (rejected stays rejected); only a candidate of the same tech is promoted.
INSERT INTO tech_aliases (tech_id, alias, source, status, reviewed_at)
SELECT DISTINCT ON (n.alias) t.id, n.alias, 'curated', 'approved', NOW()
FROM _niche n
JOIN tech_names t ON LOWER(t.canonical_name) = LOWER(n.canonical)
ORDER BY n.alias, t.id
ON CONFLICT (alias) DO UPDATE
SET status = 'approved', reviewed_at = COALESCE(tech_aliases.reviewed_at, NOW())
WHERE tech_aliases.status = 'candidate' AND tech_aliases.tech_id = EXCLUDED.tech_id;

-- Categories: only for techs without an approved category.
UPDATE tech_names t
SET category_id = c.id, category_status = 'approved',
    category_reviewed_at = COALESCE(t.category_reviewed_at, NOW())
FROM (SELECT DISTINCT category, canonical FROM _niche) n
JOIN categories c ON c.name = n.category
WHERE LOWER(t.canonical_name) = LOWER(n.canonical)
  AND t.category_status IS DISTINCT FROM 'approved';

-- Approved category keywords for the new aliases and names.
INSERT INTO category_keywords (category_id, keyword, status)
SELECT t.category_id, LOWER(t.canonical_name), 'approved'
FROM tech_names t
JOIN (SELECT DISTINCT canonical FROM _niche) n ON LOWER(t.canonical_name) = LOWER(n.canonical)
WHERE t.category_status = 'approved' AND t.category_id IS NOT NULL
ON CONFLICT (category_id, keyword) DO UPDATE SET status = 'approved';

INSERT INTO category_keywords (category_id, keyword, status)
SELECT t.category_id, ta.alias, 'approved'
FROM tech_names t
JOIN (SELECT DISTINCT canonical FROM _niche) n ON LOWER(t.canonical_name) = LOWER(n.canonical)
JOIN tech_aliases ta ON ta.tech_id = t.id AND ta.status = 'approved'
WHERE t.category_status = 'approved' AND t.category_id IS NOT NULL
ON CONFLICT (category_id, keyword) DO UPDATE SET status = 'approved';

DROP TABLE _niche;

-- 3. Package mappings (names checked against npm, PyPI and GitHub).
INSERT INTO tech_packages (tech_id, ecosystem, package)
SELECT t.id, s.ecosystem, s.package
FROM (VALUES
    ('Semgrep', 'pypi', 'semgrep'),
    ('Semgrep', 'github', 'semgrep/semgrep'),
    ('CodeQL', 'github', 'github/codeql'),
    ('Keycloak', 'github', 'keycloak/keycloak'),
    ('Sigstore', 'github', 'sigstore/sigstore'),
    ('Cosign', 'github', 'sigstore/cosign'),
    ('HashiCorp Vault', 'github', 'hashicorp/vault'),
    ('OpenSSL', 'github', 'openssl/openssl'),
    ('WireGuard', 'github', 'WireGuard/wireguard-go'),
    ('Falco', 'github', 'falcosecurity/falco'),
    ('Wazuh', 'github', 'wazuh/wazuh'),
    ('OWASP ZAP', 'github', 'zaproxy/zaproxy'),
    ('Ghidra', 'github', 'NationalSecurityAgency/ghidra'),
    ('Suricata', 'github', 'OISF/suricata'),
    ('Dependabot', 'github', 'dependabot/dependabot-core'),
    ('Gitleaks', 'github', 'gitleaks/gitleaks'),
    ('Zeek', 'github', 'zeek/zeek'),
    ('Hashcat', 'github', 'hashcat/hashcat'),
    ('Godot', 'github', 'godotengine/godot'),
    ('raylib', 'github', 'raysan5/raylib'),
    ('Defold', 'github', 'defold/defold'),
    ('MonoGame', 'github', 'MonoGame/MonoGame'),
    ('Phaser', 'npm', 'phaser'),
    ('Phaser', 'github', 'phaserjs/phaser'),
    ('Babylon.js', 'npm', '@babylonjs/core'),
    ('Babylon.js', 'github', 'BabylonJS/Babylon.js'),
    ('O3DE', 'github', 'o3de/o3de'),
    ('Stride Engine', 'github', 'stride3d/stride'),
    ('Love2D', 'github', 'love2d/love'),
    ('Aseprite', 'github', 'aseprite/aseprite'),
    ('Tiled', 'github', 'mapeditor/tiled'),
    ('libGDX', 'github', 'libgdx/libgdx'),
    ('Dear ImGui', 'github', 'ocornut/imgui'),
    ('Ren''Py', 'github', 'renpy/renpy'),
    ('Panda3D', 'github', 'panda3d/panda3d'),
    ('Three.js', 'npm', 'three'),
    ('Three.js', 'github', 'mrdoob/three.js'),
    ('ethers.js', 'npm', 'ethers'),
    ('ethers.js', 'github', 'ethers-io/ethers.js'),
    ('viem', 'npm', 'viem'),
    ('viem', 'github', 'wevm/viem'),
    ('wagmi', 'npm', 'wagmi'),
    ('wagmi', 'github', 'wevm/wagmi'),
    ('foundry-rs', 'github', 'foundry-rs/foundry'),
    ('Anchor Framework', 'npm', '@coral-xyz/anchor'),
    ('Truffle Suite', 'npm', 'truffle'),
    ('OpenZeppelin', 'npm', '@openzeppelin/contracts'),
    ('OpenZeppelin', 'github', 'OpenZeppelin/openzeppelin-contracts'),
    ('Chainlink', 'npm', '@chainlink/contracts'),
    ('Chainlink', 'github', 'smartcontractkit/chainlink'),
    ('Lightning Network', 'github', 'lightningnetwork/lnd'),
    ('Bitcoin Core', 'github', 'bitcoin/bitcoin'),
    ('IPFS', 'github', 'ipfs/kubo'),
    ('Arbitrum', 'github', 'OffchainLabs/nitro'),
    ('zkSync', 'npm', 'zksync-ethers'),
    ('zkSync', 'github', 'matter-labs/zksync-era'),
    ('Starknet', 'npm', 'starknet'),
    ('Starknet', 'github', 'starkware-libs/cairo'),
    ('Vyper', 'pypi', 'vyper'),
    ('Vyper', 'github', 'vyperlang/vyper'),
    ('Hyperledger Fabric', 'github', 'hyperledger/fabric'),
    ('Cosmos SDK', 'github', 'cosmos/cosmos-sdk'),
    ('MetaMask', 'github', 'MetaMask/metamask-extension'),
    ('Polkadot', 'github', 'polkadot-js/api'),
    ('Aave', 'github', 'aave/aave-v3-core'),
    ('Monero', 'github', 'monero-project/monero'),
    ('Litecoin', 'github', 'litecoin-project/litecoin')
) AS s(canonical, ecosystem, package)
JOIN tech_names t ON LOWER(t.canonical_name) = LOWER(s.canonical)
ON CONFLICT (tech_id, ecosystem) DO NOTHING;
