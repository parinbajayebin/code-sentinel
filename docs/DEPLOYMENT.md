# Deployment notes

How Code-Sentinel is hosted, how it is deployed, and the security settings in place.

## Public URLs

| What | URL / Target |
| --- | --- |
| Dashboard (the app) | Your Vercel deployment (`https://<your-app>.vercel.app`) |
| API status | Your Render Gateway (`https://<your-gateway>.onrender.com/healthz`) |
| GitHub webhook | `https://<your-gateway>.onrender.com/webhooks/github` |
| Source code | <https://github.com/parinbajayebin/code-sentinel> |

## Hosting

| Part | Where | URL |
| --- | --- | --- |
| Dashboard (Next.js) | Vercel | `https://<your-app>.vercel.app` |
| Gateway (FastAPI) | Render, workspace A (Docker) | `https://<your-gateway>.onrender.com` |
| Orchestrator (FastAPI + LangGraph) | Render, workspace B | its `onrender.com` URL, called only by the gateway |
| Five agents (FastAPI) | Render, workspace C | their `onrender.com` URLs, called only by the orchestrator |
| Database (Postgres + pgvector) and sign-in | Supabase | |
| Metrics, dashboard, alerts | Grafana Cloud (optional) | |
| Keep-warm pings | cron-job.org (optional) | both `/healthz` URLs every 10 minutes |

![Deployment view](design/diagrams/deployment.png)

Everything runs on free plans:

- **Three Render workspaces.** Render gives each workspace 750 free hours a month, and a free
  service sleeps after 15 idle minutes. GitHub waits only about 10 s for a webhook answer, so the
  gateway and the orchestrator have a workspace each and stay awake (about 720 hours each).
- **Keep-warm job.** A [cron-job.org](https://cron-job.org) job requests both `/healthz` URLs every
  10 minutes.
- **Agents sleep.** The orchestrator wakes each one through `/healthz` before its review call
  (`AGENT_WAKE_TIMEOUT_MS=90000`). The first review after a quiet period takes about a minute longer.
- **Public calls between services.** Workspaces don't share a private network, so each hop is a
  public HTTPS call with `SERVICE_TOKEN`.

## Images

The root [`Dockerfile`](../Dockerfile) builds any Python/FastAPI service (`python:3.12-slim`) with
`requirements.txt`, `python/packages`, `docs/design/schema/schema.sql`, and `services/${SERVICE}`,
running as the non-root `app` user. Render passes the `SERVICE` env var as the build arg:

```bash
docker build --build-arg SERVICE=gateway -t cs/gateway .
```

The style-agent has its own [`Dockerfile`](../services/style-agent/Dockerfile) (`node:22-slim` +
Python 3 + FastAPI + ESLint/Prettier/Ruff/Black in `/opt/lint` with `SANDBOX_MODE=process`). Render
can't run Docker inside a service; see the
[style-agent README](../services/style-agent/README.md#process-mode-render).

## Setting it up

**Render.** One Blueprint per workspace: [`render/gateway.yaml`](../render/gateway.yaml),
[`render/orchestrator.yaml`](../render/orchestrator.yaml) and [`render/agents.yaml`](../render/agents.yaml).
In each workspace: **New → Blueprint**, pick this repo and the file, then type the values marked
`sync: false`:

- **Secrets:** `SERVICE_TOKEN` (the same everywhere), `DATABASE_URL`, the GitHub App and LLM keys,
  and `METRICS_TOKEN`.
- **Service URLs:** the other workspaces' `onrender.com` URLs.
- **The gateway also needs** the Secret File `github-app.pem`.

**Vercel, Supabase and the GitHub App:** see the
[dashboard README](../apps/dashboard/README.md#deploy-vercel). **Database:** run
[`python/packages/cs_db/supabase_setup.sql`](../python/packages/cs_db/supabase_setup.sql) once in
the Supabase SQL Editor before starting the gateway (`deploy_start.py` runs `alembic upgrade head`
automatically at startup).

## CI/CD

**CI** is [`.github/workflows/ci.yml`](../.github/workflows/ci.yml), on every pull request and
every push to `main`:

| Job / Step | What it checks |
| --- | --- |
| `python-checks`: `ruff format --check` & `ruff check` | Formatting and lint across `python/` and `services/` |
| `python-checks`: `mypy` | Static types across `python/packages` and all 7 `services/*/app` |
| `python-checks`: `alembic upgrade head` | Applies Alembic migrations cleanly to a fresh `pgvector/pgvector:pg16` database |
| `python-checks`: `pytest -v` | Unit tests + cross-service ASGI end-to-end integration tests |
| `frontend-checks` (Node 22 & 24) | `npm ci`, `npm run lint`, `npm run build`, `npm run typecheck`, `npm run test` for `apps/dashboard` & `packages/contracts` |

- The final `ci` job fails unless both `python-checks` and `frontend-checks` succeed; it is the one check
  branch protection requires.
- The workflow token is read-only (`permissions: contents: read`), and a newer run on the same
  branch cancels the older one.

Each run gets a throwaway `pgvector/pgvector:pg16` Postgres service, so the migrations are applied
fresh and the database tests run on every push. The `ci` job runs even when a leg fails or is
skipped (`if: always()`), because GitHub counts a skipped required check as passing.

**Branch protection** is a repository setting, not a file. A repository admin enables it once:

1. Settings → Branches → Add branch ruleset (or classic branch protection rule) for `main`.
2. Turn on "Require status checks to pass before merging" and add `ci`.
3. Turn on "Require branches to be up to date before merging".

Or with the GitHub CLI:

```bash
gh api -X PUT repos/parinbajayebin/code-sentinel/branches/main/protection --input - <<< '{"required_status_checks":{"strict":true,"contexts":["ci"]},"enforce_admins":false,"required_pull_request_reviews":null,"restrictions":null}'
```

**Checking the workflow locally.** [actionlint](https://github.com/rhysd/actionlint) checks the
workflow without pushing. From the repo root, with Docker running (on Windows PowerShell use
`"${PWD}:/repo"` as the volume):

```bash
docker run --rm -v "$(pwd):/repo" -w /repo rhysd/actionlint:latest -color
```

No output and exit code 0 means the workflow is valid.

**CD:**

- **Render** redeploys a service only after CI passes on `main` (`autoDeployTrigger: checksPass`)
  and only when that service's own paths changed (`buildFilter`). Each service has a `/healthz`
  health check, so a build that doesn't start never replaces the running one.
- **Database migrations** run automatically on gateway start (`python /repo/services/gateway/deploy_start.py` executes `alembic upgrade head` before Uvicorn starts), because free Render services have no pre-deploy step.
- **Vercel** builds the dashboard from `main` with [`apps/dashboard/vercel.json`](../apps/dashboard/vercel.json).

## Security configuration

| Area | Setting |
| --- | --- |
| Transport | HTTPS only on both domains, with HSTS |
| Sign-in | Supabase Auth: email + password (8+ characters, letters and digits), GitHub, Google. Access tokens last 10 minutes |
| API auth | The gateway verifies every `/v1` token against Supabase's JWKS (ES256, issuer, audience, role) and checks the session is still signed in, so sign-out works at once |
| Two-factor | Optional authenticator app (TOTP). Once added, settings changes, connecting GitHub, fixes and signing out a device need a code from the last 10 minutes |
| Roles | Only organization admins change configuration or read the audit log; members see only the repositories they can open on GitHub |
| Webhooks | GitHub's HMAC signature is checked before anything else; an unsigned delivery gets 401 |
| Service to service | Orchestrator and agents accept only calls carrying `SERVICE_TOKEN` |
| Rate limits | 300/min per installation on webhooks, 120/min and 20 writes/min per user, 20 failed sign-ins per 15 min per IP; Supabase's own limits on sign-in and password reset |
| Database | Row-level security on every table with no policies, so Supabase's public key reads nothing; only the `prisma` role reaches the tables |
| Secrets | Only in Render, Vercel and Supabase settings, never in the repo (`.env*` and `*.pem` are git-ignored). GitHub user tokens are encrypted at rest (AES-256-GCM, `FIELD_ENCRYPTION_KEY`) |
| Browser | The browser never calls the gateway; the dashboard's server does. CSP, `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy` and `Permissions-Policy` on every page; security headers middleware on the FastAPI gateway |
| Metrics | `/metrics` needs `METRICS_TOKEN` |
| Audit | Every sensitive action is recorded with user, IP and browser (`audit_events`) |
| Style sandbox | Linters run as a non-root child process in a per-request temp folder with a timeout and memory cap; the code under review is never executed |
| Containers | Services run as the non-root `app` (or `node` for `style-agent`) user |

Details: [gateway README](../services/gateway/README.md#authentication) (authentication, rate
limits, audit log) and [dashboard README](../apps/dashboard/README.md#how-auth-works).

## Monitoring

On Grafana Cloud (free stack), from [`docs/monitoring/`](monitoring/):

- **Scraping:** two **Metrics Endpoint** scrape jobs read `/metrics` once a minute with `METRICS_TOKEN`
  as the bearer token: your gateway's `https://<your-gateway>.onrender.com/metrics` and your
  orchestrator's `https://<your-orchestrator>.onrender.com/metrics`.
- **The agents aren't scraped:** a scrape every minute would keep all five awake and use up their
  workspace's free hours. The orchestrator reports their runs, latency, last known health
  (`agent_health`) and LLM quota instead.
- **Dashboard:** [`code-sentinel.json`](monitoring/code-sentinel.json), imported with Dashboards → New
  → Import. It covers scrape status, requests, the 5xx share, latency, webhooks, rate limits, agent runs,
  latency and health, LLM quota, similar-issue lookups, memory and event-loop lag.
- **Alerts:** [`alerts.yaml`](monitoring/alerts.yaml), imported with Alert rules → More → Import →
  Prometheus YAML file. They email the default policy's contact point:

  | Alert | Fires when |
  | --- | --- |
  | `CodeSentinelServiceDown` | `/metrics` unreadable for 5 min |
  | `CodeSentinelAgentDown` | an agent's runs failed or timed out for 30 min with no success (learned from reviews, so a sleeping agent never counts) |
  | `CodeSentinelGatewayErrors` | over 5% of gateway requests are 5xx for 5 min |
  | `CodeSentinelLlmQuotaLow` | any LLM key under 15% of its quota |

## Verification checklist

| Check | Expected result |
| --- | --- |
| `GET https://<your-gateway>.onrender.com/healthz` | `200`, `orchestrator: ok`, `database: ok` |
| `GET https://<your-app>.vercel.app/` signed out | redirects to `/sign-in`; `/sign-in` `200` |
| `GET /v1/me` with no token | `401 unauthenticated` |
| `POST /webhooks/github` with no signature | `401 invalid_signature` |
| `GET /metrics` with no token | `401` |
| Security headers on the dashboard | CSP, HSTS, `X-Frame-Options: DENY`, `nosniff` present |
