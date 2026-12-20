-- Review decisions from the 2026 catalog audit. Only unreviewed candidates are
-- touched, so curated aliases and later manual decisions are never overridden.

-- Real tech names seen in mentions: discovered + StackShare.
UPDATE tech_aliases SET status = 'approved', reviewed_at = NOW()
WHERE status = 'candidate' AND alias = ANY(ARRAY[
    'kde', 'dockerfile', 'chromium', 'qwen', 'glm-5.3', 'makefile', 'genai',
    'ios', 'powershell', 'ggplot2', '.net', 'nvidia', 'json', 'openbsd', 'freebsd',
    'firebase', 'asp.net', 'playwright', 'cmake', 'objective-c', 'opencl', 'xml',
    'griddb', 'pyspark', 'linux kernel', 'matlab', 'three.js', 'milvus', 'mqtt',
    'hibernate', 'podman', 'rstudio', 'gradle', 'libgdx', 'awk', 'phpstorm', 'glsl',
    'mariadb', 'chart.js', 'nuxt.js', 'jquery', 'symfony', 'neo4j', 'snowflake',
    'cobol', 'github actions', 'sdl', 'javafx', 'delphi', 'odata', 'pycharm',
    'serverless', 'yaml', 'cypress', 'virtualbox', 'vue.js', 'marklogic', 'sbt',
    'material-ui', 'scipy', 'clion', 'autoit', 'bitbucket', 'wireshark', 'xampp',
    'openwrt', 'cygwin', 'jooq', 'puppeteer', 'mathjax', 'wsl', 'sonarqube',
    'mosquitto', 'gwt', 'dbt', 'socket.io', 'dependabot', 'nativescript',
    'indexeddb', 'jboss', 'pip', 'vert.x', 'sveltekit', 'highcharts', 'haproxy',
    'tortoisegit', 'pythonanywhere', 'scons', 'phaser', 'platformio', 'cpanel',
    'ipython', 'thymeleaf', 'eslint', 'vscodium', 'pygame', 'capacitor',
    'golangci-lint', 'dynatrace', 'k3s', 'mybatis', 'webstorm', 'ngrok',
    'asciidoctor', 'fpm', 'hbase', 'heroku', 'flatpak', 'matplotlib',
    'opentelemetry', 'objectbox', 'gatekeeper', 'mercurial', 'datagrip', 'geojson',
    'uikit', 'xcode', 'jsf', 'vbscript', 'healthchecks.io', 'notepad++', 'zustand',
    'portainer', 'openstack', 'phpmyadmin', 'primefaces'
]);

-- systemd has a category keyword but no alias.
INSERT INTO tech_names (canonical_name)
SELECT 'systemd'
WHERE NOT EXISTS (SELECT 1 FROM tech_names WHERE LOWER(canonical_name) = 'systemd')
ON CONFLICT (canonical_name) DO NOTHING;

INSERT INTO tech_aliases (tech_id, alias, source, status, reviewed_at)
SELECT id, 'systemd', 'manual', 'approved', NOW()
FROM tech_names WHERE LOWER(canonical_name) = 'systemd' ORDER BY id LIMIT 1
ON CONFLICT (alias) DO UPDATE SET status = 'approved', reviewed_at = COALESCE(tech_aliases.reviewed_at, NOW())
WHERE tech_aliases.status = 'candidate';

-- Clear junk: discovered words, countries, people, organisations, scrape artifacts.
UPDATE tech_aliases SET status = 'rejected', reviewed_at = NOW()
WHERE status = 'candidate' AND alias = ANY(ARRAY[
    'privacy', 'us', 'eu', 'house', 'week', 'computer', 'children', 'labor',
    'canada', 'jensen', 'huang', 'million', 'months', 'lot', 'super', 'zero',
    'kind', 'history', 'weather', 'oligarchs', 'newmexico', 'john', 'world',
    'github release', 'trilobites', 'thursday', 'jurassic', 'city', 'rubin',
    'european central', 'oliver', 'eu commission', 'château', 'germany',
    'paramount', 'summer', 'lgbtq', 'eggshell', 'florida', 'norway', 'paxton',
    'nasa', 'theocracy', 'silentsunday', 'self', 'eff', 'xiv', 'rehoboth', 'rm',
    'russian', 'frankfurt', 'ca', 'utah', 'charlie', 'brewster', 'tag',
    'goodbye', 'inline">re', 'limerick', 'brazil', 'belgium', 'slop', 'karen',
    'nsa', 'unitedhealth', 'gb', 'billionaire', 'chefs', 'consent', 'europe',
    'v8.1.2'
]);

-- StackShare dictionary words that cause false matches in mentions.
UPDATE tech_aliases SET status = 'rejected', reviewed_at = NOW()
WHERE status = 'candidate' AND source = 'stackshare' AND alias = ANY(ARRAY[
    'component', 'mean', 'hub', 'studio', 'cell', 'orchestrator', 'preflight',
    'watermelon', 'evergreen', 'processing', 'ava', 'reviewable', 'db', 'm3'
]);

-- Unsure names (shell, ci, sre, lean, matrix, temporal, ada, bots, ...) stay candidate.

-- Quarantine predictions whose name has no approved alias.
UPDATE predictions SET status = 'rejected'
WHERE status = 'active'
  AND NOT EXISTS (
      SELECT 1 FROM tech_aliases ta
      WHERE ta.alias = LOWER(predictions.name) AND ta.status = 'approved'
  );
