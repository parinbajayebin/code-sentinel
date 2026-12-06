# Code-Sentinel

[![CI](https://github.com/parinbajayebin/code-sentinel/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/parinbajayebin/code-sentinel/actions/workflows/ci.yml)

Code-Sentinel reviews pull requests automatically. Five independent agents (**Security, Style,
Performance, Logic, Documentation**) read the changed code in parallel, and their findings come
back as one review on the pull request, with fixes you can commit in a click.

**Live app:** <https://code-sentinel-mu.vercel.app> · **API status:** <https://code-sentinel-gateway-4osm.onrender.com/healthz>

| | |
| --- | --- |
| ![Overview](docs/screenshots/overview.jpg) | ![Review page](docs/screenshots/review-detail.jpg) |
| ![Security finding with AI fix](docs/screenshots/security-ai-fix.jpg) | ![Performance and Logic AI fixes](docs/screenshots/performance-logic-fixes.jpg) |

## What it does

**On GitHub**

- Opening or updating a pull request starts a review. A Check Run appears within seconds.
- Findings from different agents on the same lines are merged into one comment and ranked by severity.
- Each comment carries a fix you can commit. **Apply all fixes** commits them all at once.
- A finding similar to an earlier one in your organization is marked "Seen before".

**On the dashboard**

- Sign in with email, GitHub or Google, with an optional authenticator app.
- Connect repositories, and set each agent to Off, Comment or Block merge.
- Follow a review while it runs, read findings by file, commit or dismiss fixes.
- Review history, signed-in devices and an audit log for admins.

## How it fits together

![Architecture](docs/design/diagrams/architecture.png)

| Part | What | More |
| --- | --- | --- |
| Dashboard | Next.js 16 app. The browser only talks to the dashboard's own server | [`apps/dashboard`](apps/dashboard/README.md) |
| Gateway | Python 3.12 + FastAPI: webhooks, sign-in checks, the `/v1` API, publishing to GitHub | [`services/gateway`](services/gateway/README.md) |
| Orchestrator | Python 3.12 + FastAPI + LangGraph: calls the agents in parallel, merges and ranks findings | [`services/orchestrator`](services/orchestrator/README.md) |
| Five agents | Independent FastAPI services behind the same OpenAPI contract | [`services/`](services/) |
| Database and sign-in | Supabase Postgres with pgvector via SQLAlchemy 2.0 + Alembic; Supabase Auth | [`python/packages/cs_db`](python/packages/cs_db/) |
| Shared packages | TypeScript/Zod (`packages/contracts`) and Python (`python/packages/cs_*`) | [`python/packages/`](python/packages/) |

One review, end to end: GitHub sends a webhook → the gateway checks it and creates the Check Run →
the orchestrator calls the agents → it merges and ranks their findings → the gateway posts the
comments → the dashboard shows the same review.

## Getting started

Requires **Python 3.12+** (backend services) and **Node.js 22.12+** (Next.js dashboard and shared contracts).

```bash
pip install -r requirements.txt
npm install
```

Run backend & frontend verification:

```bash
python -m ruff check python services
python -m pytest
npm run build
npm run test
```

To run the whole pipeline locally:

1. Copy each service's `.env.example` to `.env`, all seven with the same `SERVICE_TOKEN`.
2. Apply Alembic migrations in `python/packages/cs_db` (when running against Postgres + `pgvector`):

   ```bash
   cd python/packages/cs_db && alembic upgrade head
   ```

3. Start the agents, orchestrator, and gateway (`PYTHONPATH=python/packages:services/<name>`):

   ```bash
   uvicorn app.main:app --host 0.0.0.0 --port 8080   # from services/gateway
   ```

   The other backend services are `orchestrator` (`8080`/`8086`), `security-agent` (`8081`), `style-agent` (`8082`),
   `performance-agent` (`8083`), `logic-agent` (`8084`), and `documentation-agent` (`8085`).
4. Start the dashboard on `http://localhost:3001`:

   ```bash
   npm run dev -w @code-sentinel/dashboard
   ```

Each README under [`services/`](services/) and [`apps/dashboard`](apps/dashboard/README.md) lists
its environment variables and a step-by-step check.

## Where to find more

| Topic | Location |
| --- | --- |
| Documentation, design specs, and screenshots | [`docs/`](docs/) |
| Architecture diagrams and database schema | [`docs/design/`](docs/design/) |
| API specifications (OpenAPI) | [`docs/design/openapi/`](docs/design/openapi/) |
| Hosting, CI/CD, branch protection, security and monitoring | [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) |
| CI workflow | [`.github/workflows/ci.yml`](.github/workflows/ci.yml) |

## Deployment

| Part | Where |
| --- | --- |
| Dashboard | Vercel, `https://code-sentinel-mu.vercel.app` |
| Gateway, orchestrator, five agents | Render, `https://code-sentinel-gateway-4osm.onrender.com` |
| Database and sign-in | Supabase |

Everything runs on free plans, and each service redeploys after CI passes on `main`. Details are in
[`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md).

## Team

| Area | Members |
| --- | --- |
| Orchestration | Parin Makwana |
| Agent Services | Parin Makwana |
| Backend & Database | Parin Makwana |
| Integrations & DevOps | Parin Makwana |
| Frontend | Parin Makwana |
