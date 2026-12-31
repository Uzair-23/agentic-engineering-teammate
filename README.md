# Agentic Software Engineering Teammate

An AI software-engineering teammate that takes a well-scoped GitHub issue, investigates the repository with code evidence, proposes a structured implementation plan for human approval, applies edits inside an isolated sandbox, runs permitted tests, reviews its own diff, and opens a draft pull request for human review. Its output is a reviewable branch and draft pull request—it never merges pull requests automatically or deploys to production.

## Current Status

**Phase 8: Frontend dashboard and live execution experience** (monotonic `agent_events.seq` + Redis Pub/Sub wake-ups + resumable SSE streams `/api/v1/stream` and `/api/v1/tasks/{id}/stream`, canonical `FailureReason` catalog `/api/v1/meta/failure-reasons`, `/api/v1/dashboard/summary` with 30-day denominators, `/api/v1/tasks/{id}/usage` and `/api/v1/usage/llm`, dev-only `scripts.seed_demo_tasks`, `useEventStream` hook with 10s polling fallback, responsive Next.js dashboard, `/tasks` filters + cursor pagination, tabbed `/tasks/[id]` workspace with sticky header, action banner, stage-grouped timeline, logs, and failure panel, plus Next.js security headers).

## Repository Layout

- `apps/web/` — Next.js (TypeScript strict, App Router, Tailwind CSS) dashboard (`/`, `/repositories`, `/repositories/[id]`, `/tasks`, `/tasks/[id]` investigation & plan approval UI)
- `packages/shared-schemas/` — Shared strict Pydantic schemas (`InvestigationReport`, `ImplementationPlan`, `PlanArtifactMetadata`)
- `packages/github-client/` — Framework-free read-only GitHub App & REST API client (`httpx`, `PyJWT[crypto]`, `pydantic`)
- `services/api/` — FastAPI application, SQLAlchemy 2.0 async models, Alembic migrations, `/health`, `/ready`, and `/api/v1` endpoints including `/tasks/{id}/plan` and `/tasks/{id}/plan/decision` (see [services/api/README.md](services/api/README.md))
- `services/agent-worker/` — LangGraph investigation/planning workflow with durable PostgreSQL checkpoints, `LLMRouter` (`llm/router.py`), `policies/command_policy.py`, `policies/plan_guard.py`, and Celery worker + `celery-beat` `sweep_approvals`
- `services/sandbox-worker/` — Isolated shallow-checkout prototype (`checkout/` module and `python -m checkout` CLI under Compose `tools` profile)
- `infra/docker/` — Non-root Dockerfiles for `api`, `web`, `agent-worker`, and `sandbox-worker`
- `.github/workflows/ci.yml` — Offline CI checks for `api`, `agent-worker` (+ `evaluation`), `github-client`, `sandbox-worker`, `shared-schemas`, and `web`
- `docker-compose.yml` — Local `postgres` (16), `redis` (7), `api`, `web`, `agent-worker`, `celery-beat`, and `sandbox-worker` (`tools` profile)
- `Makefile` — Convenience targets for stack lifecycle, migrations, seeding, `smee`, linting, typechecking, tests, and evaluation

## Prerequisites

- Docker Desktop / Docker Compose (`postgres:16-alpine`, `redis:7-alpine`)
- Python `3.12` and `uv`
- Node.js `22` and `npm`
- GNU `make` (optional; all `Makefile` targets run standard `cd ... && ...` commands)

## Setup

### 1. Configure environment variables

Copy `.env.example` to `.env` and replace the placeholder values (`<...>`) with your local values (never commit `.env`):

```bash
cp .env.example .env
```

Key variables in `.env`:
- **LLM:** `GROQ_API_KEY`, `LLM_PRIMARY_PROVIDER=groq`, `LLM_PRIMARY_MODEL=openai/gpt-oss-120b`, `LLM_MAX_REQUEST_TOKENS=6000`, `LLM_FALLBACK_ENABLED=false` (keep disabled until evaluation passes)
- **Postgres & Redis:** `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `DATABASE_URL` (`postgresql+asyncpg://...`), `REDIS_URL`
- **API & Web:** `ENVIRONMENT`, `LOG_LEVEL`, `CORS_ORIGINS`, `DEV_USER_EMAIL`, `NEXT_PUBLIC_API_BASE_URL`
- **Optional host port overrides (if defaults `5432`/`6379`/`3000` are busy):** `POSTGRES_HOST_PORT`, `REDIS_HOST_PORT`, `WEB_HOST_PORT`

### 2. Start the Docker Compose stack

```bash
make up
# or: docker compose up -d --build
```

Verify all containers are healthy:

```bash
docker compose ps
```

### 3. Run migrations and seed local dev data

From a host shell where Postgres is reachable on `127.0.0.1` (`${POSTGRES_HOST_PORT:-5432}`):

```bash
# Set DATABASE_URL pointing to 127.0.0.1:<POSTGRES_HOST_PORT> when running Alembic/seed from the host
cd services/api
uv sync
uv run alembic upgrade head
uv run python -m scripts.seed_dev_data
# Optional (dev only): seed demo tasks covering every UI & failure state
docker compose run --rm api python -m scripts.seed_demo_tasks
```

*(With `DATABASE_URL` set in your shell, you can also run `make migrate` and `make seed` from the repo root.)*

### 4. Access the running apps

- **Web UI:** `http://localhost:3000` (or `http://localhost:${WEB_HOST_PORT}`)
- **API Swagger UI:** `http://127.0.0.1:8000/docs`
- **API ReDoc:** `http://127.0.0.1:8000/redoc`
- **API Details & Examples:** [services/api/README.md](services/api/README.md)

## GitHub App Setup (Optional, for Phase 2 Integration)

Keep `GITHUB_INTEGRATION_ENABLED=false` until you have configured a GitHub App and local secret files. Never commit real secrets, webhook secrets, or `.pem` files.

1. **Create a GitHub App** with **read-only** repository permissions (write permissions are deferred until Phase 7):
   - **Repository permissions:** `Contents: Read-only`, `Issues: Read-only`, `Metadata: Read-only`
   - **Account permissions:** None
   - **Subscribe to events:** `Installation`, `Installation repositories` (and optionally `Issues`)
2. **Configure URLs** in the GitHub App settings:
   - **Setup URL:** `http://localhost:8000/api/v1/github/callback` (leave **Request user authorization (OAuth) during installation** unchecked; check **Redirect on update** if desired)
   - **Webhook URL:** `<your-smee-or-tunnel-url>/api/v1/webhooks/github` (for local development, create a channel at `https://smee.io` and forward it to `http://127.0.0.1:8000/api/v1/webhooks/github`)
   - **Webhook secret:** generate a strong random string (`>= 16` chars) and set `GITHUB_WEBHOOK_SECRET` in `.env`
3. **Place the private key file** (generated from GitHub App settings):
   - Save the downloaded `.pem` file on the host at `./secrets/github-app.pem` (this directory is gitignored and excluded by `.dockerignore`).
   - Compose mounts `./secrets/github-app.pem` read-only at `/run/secrets/github-app.pem` inside `api` and `sandbox-worker`; set `GITHUB_APP_PRIVATE_KEY_PATH=/run/secrets/github-app.pem` in `.env`.
4. **Update `.env`** from [.env.example](.env.example):
   - Set `GITHUB_INTEGRATION_ENABLED=true`, `GITHUB_APP_ID=<app-id>`, `GITHUB_APP_SLUG=<app-slug>`, `GITHUB_WEBHOOK_SECRET=<webhook-secret>`, `STATE_SIGNING_SECRET=<random-32+-char-secret>`, and `WEB_BASE_URL=http://localhost:3000` (or `http://localhost:${WEB_HOST_PORT}`).
5. **Forward local webhooks with `smee`:**
   ```bash
   export SMEE_URL="https://smee.io/<channel-id>"
   make smee
   # Run the printed npx smee-client command in a separate terminal
   ```

## Running Checks

With `TEST_DATABASE_URL` and `TEST_REDIS_URL` pointing to your running Compose Postgres and Redis on `127.0.0.1`, run everything from the repo root:

```bash
make check
```

Or per service:

- **API (`services/api`):**
  ```bash
  cd services/api
  uv run ruff check .
  uv run ruff format --check .
  uv run mypy .
  uv run pytest -v
  ```
- **Agent Worker (`services/agent-worker`, mocked SDK/fakes only):**
  ```bash
  cd services/agent-worker
  uv run ruff check .
  uv run ruff format --check .
  uv run mypy .
  uv run pytest -v
  ```
- **GitHub Client (`packages/github-client`, `MockTransport` only):**
  ```bash
  cd packages/github-client
  uv run ruff check .
  uv run ruff format --check .
  uv run mypy .
  uv run pytest -v
  ```
- **Sandbox Worker (`services/sandbox-worker`, local bare repo only):**
  ```bash
  cd services/sandbox-worker
  uv run ruff check .
  uv run ruff format --check .
  uv run mypy .
  uv run pytest -v
  ```
- **Shared Schemas (`packages/shared-schemas`):**
  ```bash
  cd packages/shared-schemas
  uv run ruff check .
  uv run ruff format --check .
  uv run mypy .
  uv run pytest -v
  ```
- **Frontend (`apps/web`):**
  ```bash
  cd apps/web
  npm run lint
  npm run typecheck
  npm test
  npm run build
  ```
- **Investigation & Plan Evaluation (Phase 3/4, offline tests vs live harness):**
  - Offline unit tests (mocked LLMs, run in CI):
    ```bash
    cd services/agent-worker
    uv run ruff check ../../evaluation
    uv run ruff format --check ../../evaluation
    uv run mypy ../../evaluation
    uv run pytest -v ../../evaluation/investigation/tests
    ```
  - Live evaluation against your synced sample repository (set `EVAL_REPO_FULL_NAME=<owner>/<repo>` in `.env`, never commit it; outputs land in gitignored `eval-results/` as `results.json` and `summary.md`):
    ```bash
    make eval EVAL_ARGS="--dry-run"
    make eval EVAL_ARGS="--limit 2 --cases c1-precise,c6-vague"
    make eval-plan EVAL_ARGS="--dry-run"
    make eval-plan EVAL_ARGS="--limit 2 --cases c1-precise"
    # Switch primary model to record side-by-side comparison in eval-results/summary.md
    LLM_PRIMARY_MODEL=qwen/qwen3.8-27b make eval
    ```

## Sandbox Safety

- Repository edits and static checks execute inside disposable Docker containers managed exclusively by `sandbox-manager` (`services/sandbox-worker`), the only service mounted with `/var/run/docker.sock`.
- Coding containers run as non-root UID `10001` with a read-only root filesystem, dropped Linux capabilities, `no-new-privileges`, `network_mode=none`, strict memory/CPU/PID/ulimit caps, zero mounted secrets, and automatic destruction on completion, timeout, or cancellation.
- **Connect only repositories you control** during MVP operation; containers reduce blast radius but do not replace microVM isolation against hostile kernel exploits.

## Stack Management

- `make up` — Build and start `postgres`, `redis`, `api`, and `web`
- `make logs` — Follow Compose logs
- `make down` — Stop containers while preserving the `postgres_data` volume
- `docker compose down -v` — Stop containers and remove `postgres_data` (resets local DB)

## Creating a pull request

By default, external GitHub writes are disabled (`GITHUB_WRITE_ENABLED=false` in `.env.example`). When a task reaches `AWAITING_HUMAN_REVIEW`, the dashboard displays the verification verdict, diff, test report, and a deterministic plain-text preview of the draft PR title and body.

To enable branch and **draft** PR creation on a repository you control:

1. **Update GitHub App permissions** in your GitHub App settings (**Permissions & events**):
   - **Contents:** `Read and write`
   - **Pull requests:** `Read and write`
   - **Issues:** `Read-only`
   - **Metadata:** `Read-only`
   - Under **Subscribe to events**, enable **Pull request** so PR state changes (`opened`, `closed`, `reopened`, `ready_for_review`, `converted_to_draft`, `synchronize`) sync back to the dashboard.
2. **Accept the updated permissions** on the GitHub App installation (**Installations -> Configure -> Review new permissions -> Accept**). If the installation has not accepted the new permissions, publishing stops safely with `GITHUB_PERMISSION_NOT_GRANTED`.
3. **Enable the write kill switch** in your local `.env` (never commit `.env` or real secrets):
   ```env
   GITHUB_WRITE_ENABLED=true
   ```
4. **Approve in the dashboard**: On `/tasks/<task-id>`, click **Approve and create draft PR** and confirm the dialog. The worker verifies the approval hashes, creates the branch and commit via Git Data APIs, opens a **draft** pull request (`draft=true`), and links it to the task and `/tasks/<task-id>/report`. It never merges PRs or force-pushes.

## Deploy on EC2

Run these steps on an Ubuntu EC2 VM (user `ubuntu`) with Docker and Docker Compose v2 installed and ports `80`/`443` open in the security group:

```bash
# 1. Create directories and clone the repo
sudo mkdir -p /opt/agentic/app /opt/agentic/secrets /opt/agentic/env
sudo chown -R ubuntu:ubuntu /opt/agentic
git clone <repo-url> /opt/agentic/app
cd /opt/agentic/app

# 2. Populate environment file and Docker secrets (see .env.staging.example for the full list)
cp .env.staging.example /opt/agentic/env/staging.env
chmod 600 /opt/agentic/env/staging.env

# Generate bcrypt hash for the temporary Caddy basic-auth gate
docker run --rm caddy:2.8-alpine caddy hash-password --plaintext '<strong-password>'
# Paste the hash into BASIC_AUTH_HASH in /opt/agentic/env/staging.env

# Create all required secret files under /opt/agentic/secrets/ and lock down permissions
chmod 700 /opt/agentic/secrets
chmod 600 /opt/agentic/secrets/*

# 3. Deploy (pulls, builds with NEXT_PUBLIC_API_BASE_URL, runs migrations, starts stack, runs smoke checks)
./scripts/ops/deploy.sh

# 4. Tail logs or roll back if needed
./scripts/ops/logs.sh          # or: ./scripts/ops/logs.sh api caddy
./scripts/ops/rollback.sh --previous-commit
```
