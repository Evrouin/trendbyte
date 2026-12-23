# TrendByte

A tech trend intelligence system that tracks emerging technologies across developer communities, analyzes momentum with ML/NLP, and presents insights via a real-time dashboard.

- Dashboard: https://trendbytedashboard.evrouin.com
- API: https://trendbyte.evrouin.com
- Frontend repo: https://github.com/Evrouin/trendbyte-dashboard

## Features

- 7 collectors (GitHub, Hacker News, Reddit, Dev.to, Lobsters, Stack Overflow, Mastodon)
- Tech extraction: approved-alias entity ruler + trained spaCy NER (registry-gated)
- VADER sentiment analysis on post titles
- Trend scoring with time decay, star normalization, and source diversity bonus
- Rising star predictor with confidence scoring
- Trend model (calibrated logistic regression / gradient boosting on daily per-tech features), shadow-mode rollout
- Category model trained on reviewed labels (suggestions only)
- Is-tech classifier scores candidate names for review
- Lifecycle detection (rising, peaking, stable, declining)
- Correlation detection (Pearson correlation on weekly patterns)
- Content generation (daily signal, weekly recap, monthly report) with Twitter publishing
- Auto data cleanup pipeline (weekly)
- HMAC request signing security
- 10 categories (ai, web, devops, languages, databases, security, mobile, gaming, crypto, tools)
- Database-backed dynamic categories with auto-keyword suggestion
- Display name normalization (150+ canonical tech names)
- FastAPI with rate-limited REST endpoints and in-memory caching
- HTTP cache headers for CDN/browser caching
- Scheduled daily/weekly/training pipelines via GitHub Actions
- Dependency scanning workflow
- SonarCloud quality gate integration

## Architecture

```
src/
├── collectors/          Data ingestion (7 sources)
├── analysis/            Scoring, sentiment (VADER), rising stars, predictor, training
├── bot/                 Twitter/X posting
├── rendering/           HTML to PNG via Playwright + Jinja2
├── models/              Domain entities (dataclasses)
├── features/            Mention linking, daily per-tech stats, trend dataset
├── ml/                  Model registry, trend / NER / is-tech / category models, health
├── gateway.py           Database gateway (PostgreSQL)
├── categorization/      NER, stopwords, normalizer, display names, categorizer
├── content/             Weekly/daily content generation
├── infra/               Config, logger, migration runner, circuit breaker
├── pipeline/            Daily pipeline (main.py), weekly, cleanup, backfill
└── repository/          Database access

api/
├── __init__.py          FastAPI app (CORS, rate limiting, cache middleware)
├── cache.py             In-memory TTL cache decorator
├── db.py                Connection helper
└── routes/              trends, predictions, categories, stats, news
```

## API Endpoints

| Endpoint | Description |
|----------|-------------|
| `GET /api/trends` | Top trends (filterable by days, limit, category) |
| `GET /api/trends/{name}` | Trend detail with score history and related trends |
| `GET /api/trends/{name}/lifecycle` | Trend lifecycle phase (rising, peaking, stable, declining) |
| `GET /api/trends/by-category` | Trends grouped by category |
| `GET /api/predictions` | Rising star predictions |
| `GET /api/ml/health` | Active models, source freshness, junk share, live precision, problems |
| `GET /api/correlations` | Top correlated tech pairs |
| `GET /api/categories` | All categories with keywords |
| `GET /api/categories/predict?text=` | ML-predicted category for text |
| `GET /api/stats` | System stats (totals, sources, last run) |
| `GET /api/news` | Recent posts with source and date range filters |
| `GET /api/content/daily` | Daily signal content |
| `GET /api/content/weekly` | Weekly recap content |
| `GET /api/content/monthly` | Monthly report content |

Category coverage: `GET /api/categories` and `GET /api/trends/by-category` add a `coverage` object to each category (`techs`, `active_techs_30d`, `mentions_30d`, `trend_rows_90d`, `sufficient`, `reason`). A category is `sufficient: false` (limited data) when fewer than 5 of its technologies were active in the last 30 days or it had fewer than 50 linked mentions; `reason` says why in plain text. `GET /api/methodology` returns the thresholds and the same coverage under `categories`. Coverage grows as sources are added.

## ML Features

- **Trend Scoring** — time-decayed, star-normalized, source-diversity-boosted scoring
- **VADER Sentiment** — social media optimized sentiment analysis on post titles
- **Rising Stars** — rule baseline (served by default) plus a trained trend model in shadow mode; switch with `PREDICTIONS_SOURCE=model`
- **Lifecycle Detection** — classifies trends as rising, peaking, stable, or declining via linear regression
- **Category Model** — trained only on reviewed tech→category labels; writes suggestions, never keywords
- **Correlation Detection** — finds techs that trend together using Pearson correlation on weekly patterns

## Scoring Algorithm

Each mention is scored using:

1. Star normalization — source-specific multipliers (Reddit 0.02, HN 0.33, GitHub 0.1)
2. Time decay — 7-day half-life, recent mentions weighted exponentially higher
3. Source diversity bonus — 2^n where n is the number of distinct sources
4. Frequency bonus — log2(mentions + 1) rewards consistent discussion
5. Sentiment multiplier — VADER compound score provides up to 20% boost

Growth is calculated as velocity change: mention rate in the recent half vs the older half.

## Setup

```bash
git clone https://github.com/Evrouin/trendbyte.git
cd trendbyte

pip install -e ".[dev]"
pip install -r requirements.txt

cp .env.example .env
make migrate-local
```

## Usage

```bash
python -m src.pipeline.main --no-post              # Full pipeline without Twitter
python -m src.pipeline.main --dry-run              # No DB writes, no posting
python -m src.infra.migrate                        # Run migrations
python -m src.features.linking --all               # Link all mentions to techs
python -m src.features.daily_stats --backfill 2026-05-01   # Rebuild daily stats
python -m src.analysis.train                       # Label predictions, train and register models
python -m src.ml.registry list trend               # Inspect model versions
python -m src.ml.review list --limit 50            # Review candidate tech names
python -m src.pipeline.health_check                # Data and model health (exit 1 on problems)
```

## Configuration

| Variable | Required | Description |
|----------|----------|-------------|
| DATABASE_URL | Yes | PostgreSQL connection string |
| GITHUB_TOKEN | Yes | GitHub personal access token |
| REDDIT_CLIENT_ID | Yes | Reddit API client ID |
| REDDIT_CLIENT_SECRET | Yes | Reddit API client secret |
| REDDIT_USER_AGENT | Yes | Reddit API user agent |
| PREDICTIONS_SOURCE | No | `rule` (default) serves rising-star rule predictions; `model` serves the trained trend model's predictions (`trend:v<N>`) |
| HMAC_SECRET | No | When set, every request except `/`, `/health` and the docs must carry a valid `X-Timestamp`/`X-Signature` |
| RATE_LIMIT | No | Per-client limit for all endpoints, default `120/minute` (dashboard pages fire several requests per view) |
| RATE_LIMIT_HEAVY | No | Stricter per-client limit for `/api/trends/{name}` and `/api/correlations`, default `30/minute` |
| TRUSTED_PROXY_HOPS | No | Number of proxies that append to `X-Forwarded-For`, default `1` (Render). `0` ignores the header |
| RATE_LIMIT_ENABLED | No | `true` to enforce rate limits; off by default until client IPs are verified in production |
| CLIENT_IP_HEADER | No | Header carrying the visitor IP from the CDN, default `CF-Connecting-IP` (Cloudflare). Empty disables it |
| ORIGIN_SECRET | No | When set, every request except `/health` must carry `X-Origin-Secret` with this value (added by a Cloudflare Transform Rule), otherwise `403`. Also makes `CLIENT_IP_HEADER` trusted only on requests that carry it |
| HMAC_SECRET_PREVIOUS | No | Previous signing secret, accepted alongside `HMAC_SECRET` only while rotating; remove afterwards |
| ADMIN_TOKEN | No | Enables the review admin at `/admin`. Unset: every `/admin` route is a 404 |
| RATE_LIMIT_ADMIN | No | Per-client limit for `/admin` routes, default `30/minute` (applies when `RATE_LIMIT_ENABLED=true`) |
| TWITTER_API_KEY | No | X API consumer key |
| TWITTER_API_SECRET | No | X API consumer secret |
| TWITTER_ACCESS_TOKEN | No | X API access token |
| TWITTER_ACCESS_SECRET | No | X API access token secret |

## Review admin

A browser UI for reviewing model output: candidate tech names (approve or reject, most uncertain first so each decision teaches the model the most) and category suggestions (accept, reject, or set a category by hand). Every decision is written to the `review_audit` table.

Set `ADMIN_TOKEN` (a long random string) on the API and open `/admin`. Sign in with the token; the browser gets an HttpOnly, Secure, SameSite=Strict session cookie (12 hours) that holds a signed session, not the token. Scripts can call the JSON API with `Authorization: Bearer <token>`:

- `GET /admin/api/candidates?order=uncertain|score|mentions&limit=50&offset=0`
- `POST /admin/api/candidates/decide` with `{"approve": [...], "reject": [...], "note": null}`
- `GET /admin/api/categories/suggestions?limit=50`
- `POST /admin/api/categories/decide` with `{"accept": [tech_id], "reject": [tech_id], "set": [{"tech_id": 1, "category": "web"}]}`
- `GET /admin/api/audit?limit=100`

The admin is outside `/api`, so HMAC signing and the dashboard proxy do not apply to it. It needs HTTPS (the cookie is Secure). After reviewing, re-run the scoring and category jobs so the models learn from the new labels.

## Rate limits

Enforcement is off unless `RATE_LIMIT_ENABLED=true`. When enabled, requests are limited per client IP (`RATE_LIMIT`, and `RATE_LIMIT_HEAVY` for the two heavy endpoints; heavy-endpoint requests also count toward `RATE_LIMIT`). `/`, `/health`, `/docs`, `/redoc` and `/openapi.json` are never limited. Counters are in memory, so each API instance keeps its own budget.

An exceeded limit returns `429` with the usual error shape and the seconds until the window resets:

```
HTTP/1.1 429 Too Many Requests
Retry-After: 42
Content-Type: application/json

{"error": "Rate limit exceeded"}
```

Client IP resolution, in order:

1. Valid HMAC signature plus a syntactically valid `X-Client-IP` header: that IP. A server-side proxy (the Nuxt dashboard server) must sign each request and forward the end user's IP in `X-Client-IP`; otherwise all users share the proxy's budget. The header is ignored on unsigned requests.
2. `CLIENT_IP_HEADER` (default `CF-Connecting-IP`). The API is served through Cloudflare, which sets this header to the visitor's IP; behind Cloudflare the right-most `X-Forwarded-For` entry is a Cloudflare edge shared by many visitors. A caller that reaches the Render origin directly can set this header, so with `ORIGIN_SECRET` set the header is used only on requests that carry the origin secret (see below); otherwise it falls through to step 3.
3. `X-Forwarded-For`, counting from the right: the `TRUSTED_PROXY_HOPS`-th entry from the end. Left entries are supplied by the caller and can be spoofed, so they are never used.
4. The socket peer address, then `unknown`.

### Observability

- At startup one INFO line shows the effective settings (booleans only for anything secret):
  `rate limiting: enabled=True default=120/minute heavy=30/minute client_ip_header=CF-Connecting-IP trusted_hops=1 hmac=True hmac_previous=False origin_lock=True`
- When enabled, responses on limited routes carry `X-RateLimit-Limit` and `X-RateLimit-Remaining`. If `Remaining` counts down across requests from different visitors, they all share one key (for example the dashboard proxy is not sending a signed `X-Client-IP`). Missing headers on `/api/*` mean enforcement is off.
- Every 5 minutes of traffic one INFO line reports `rate limit keys last 300s: distinct=<n> max_hits_per_key=<m>`. No IPs are logged. `distinct=1` with a large `max_hits_per_key` means every request lands on a single key. The line is written when the first request after the window arrives, so it needs traffic.

Rotating `HMAC_SECRET` without a 401 window: set `HMAC_SECRET` to the new secret and `HMAC_SECRET_PREVIOUS` to the old one, switch every client to the new secret, then remove `HMAC_SECRET_PREVIOUS`.

## Origin lock with Cloudflare

Without it, anyone who finds the `onrender.com` URL can skip Cloudflare and forge `CF-Connecting-IP`. With `ORIGIN_SECRET` set, the API answers `403 {"error": "Forbidden"}` to any request lacking `X-Origin-Secret: <secret>`. `/health` is exempt because Render's health check calls the origin directly. The check runs before rate limiting and HMAC, and the header is removed before routes see it.

1. In Cloudflare (zone `evrouin.com`): Rules > Transform Rules > Modify Request Header > Create rule. Match hostname equals `trendbyte.evrouin.com`. Action: Set static, header `X-Origin-Secret`, value a long random string (`openssl rand -hex 32`).
2. In Render, set `ORIGIN_SECRET` to the same value and let the service redeploy.
3. Verify: `curl -i https://<service>.onrender.com/api/trends` returns `403`; `curl -i https://trendbyte.evrouin.com/health` returns `200`; an HMAC-signed request through the custom domain works.
4. The dashboard keeps working because its server proxy calls the custom domain, so Cloudflare adds the header.

To rotate: update the Transform Rule and `ORIGIN_SECRET` together (a short 403 window is expected). Deploy the rule first only if you can tolerate the same window.

## Move the API to Singapore

A Render service's region cannot be changed, so create a new service.

1. Render dashboard: New > Web Service from the same repo and branch, same build and start commands, `region: singapore` (in `render.yaml` add `region: singapore`).
2. Copy every environment variable from the old service, including `DATABASE_URL`, `HMAC_SECRET`, `ORIGIN_SECRET` and the rate limit settings. Check the database is reachable from Singapore and its latency is acceptable.
3. Deploy and check `https://<new-service>.onrender.com/health` (and an API call via the custom domain once step 4 is done; direct `onrender.com` calls need `X-Origin-Secret` when the lock is on).
4. Add `trendbyte.evrouin.com` as a custom domain on the new service. Render asks you to verify it with the DNS record it shows, so keep that record in Cloudflare until verification succeeds.
5. In Cloudflare, point the `trendbyte` CNAME at the new service's `onrender.com` hostname.
6. Verify through `https://trendbyte.evrouin.com` (dashboard loads, rate limit headers present, startup log line on the new service shows the expected settings).
7. Delete the old service and its custom-domain entry once traffic has moved.

## Scheduling

| Workflow | Schedule | Description |
|----------|----------|-------------|
| Daily | 2 PM UTC | Collect, link, build daily stats, score, predict (rule + model shadow), health check |
| Weekly | Sun 6 PM UTC | Data cleanup (normalization, same-day duplicate removal), then generate weekly content (no posting) |
| Training | Mon 12 PM UTC | Label past predictions, train trend / category / NER / is-tech models into `model_registry`; promote only if better than active and baselines |
| Feature Backfill | Manual | Migrate, link all mentions, rebuild daily stats from a start date |
| Dependency Scanning | On schedule | Check for vulnerable dependencies |
| SonarCloud | On push | Code quality scan |

## Development

```bash
make db-up          # local Postgres in Docker (localhost:55432)
make lint           # ruff format check + ruff check
make format         # apply ruff formatting and fixes
make typecheck      # mypy (config in pyproject.toml)
make test-unit      # tests without a database (integration tests skip)
make test           # full suite against local Postgres, coverage gate 70%
make audit          # pip-audit on requirements.txt
make check          # lint + typecheck + test + audit
```

CI (`.github/workflows/ci.yml`) runs the same checks on pushes to `main`/`develop` and pull requests to `main`: `ruff format --check`, `ruff check`, `mypy`, and `pytest` with the 70% coverage gate against a `postgres:16` service.

Integration tests create and drop a throwaway database per test and refuse non-local URLs.

### Production rollout

1. Deploy; the daily job applies pending migrations (011-023).
2. Run the Feature Backfill workflow once (start `2026-05-01`).
3. Run the Training workflow; check `GET /api/ml/health` and `python -m src.ml.registry list trend`.
4. After 2-3 weeks of shadow predictions beating the rule on live precision, set `PREDICTIONS_SOURCE=model` on the API.

## Tech Stack

- Python 3.14, FastAPI, psycopg 3, spaCy, scikit-learn, VADER, Playwright
- PostgreSQL (Neon)
- GitHub Actions, Render (deployment)
- SonarCloud (quality)

## License

MIT
