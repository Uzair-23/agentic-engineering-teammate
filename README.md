# Agentic Software Engineering Teammate

An AI software-engineering teammate that takes a well-scoped GitHub issue, investigates the repository with code evidence, proposes a structured implementation plan for human approval, applies edits inside an isolated sandbox, runs permitted tests, reviews its own diff, and opens a draft pull request for human review. Its output is a reviewable branch and draft pull request—it never merges pull requests automatically or deploys to production.

## Current Status

**Phase 1: project foundation and backend skeleton** (FastAPI API + Alembic/Postgres + Redis + Compose stack + Next.js web shell + LLM Router with Gemini primary and disabled Groq fallback).

## Repository Layout

- `apps/web/` — Next.js (TypeScript strict, App Router, Tailwind CSS) dashboard shell
- `services/api/` — FastAPI application, SQLAlchemy 2.0 async models, Alembic migrations, `/health`, `/ready`, and `/api/v1` endpoints (see [services/api/README.md](services/api/README.md))
- `services/agent-worker/` — Validated `LLM_*` settings and shared `LLMRouter` (`llm/router.py`) with Gemini `generateContent` adapter and disabled-by-default Groq fallback adapter
- `infra/docker/` — Non-root Dockerfiles for `api` and `web`
- `.github/workflows/ci.yml` — CI checks for `api`, `agent-worker`, and `web`
- `docker-compose.yml` — Local `postgres` (16), `redis` (7), `api`, and `web` stack
- `Makefile` — Convenience targets for stack lifecycle, migrations, seeding, linting, typechecking, and tests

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
- **LLM:** `GEMINI_API_KEY`, `LLM_PRIMARY_PROVIDER=gemini`, `LLM_PRIMARY_MODEL`, `LLM_FALLBACK_ENABLED=false` (keep disabled until evaluation passes)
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
```

*(With `DATABASE_URL` set in your shell, you can also run `make migrate` and `make seed` from the repo root.)*

### 4. Access the running apps

- **Web UI:** `http://localhost:3000` (or `http://localhost:${WEB_HOST_PORT}`)
- **API Swagger UI:** `http://127.0.0.1:8000/docs`
- **API ReDoc:** `http://127.0.0.1:8000/redoc`
- **API Details & Examples:** [services/api/README.md](services/api/README.md)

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
- **Frontend (`apps/web`):**
  ```bash
  cd apps/web
  npm run lint
  npm run typecheck
  npm run build
  ```

## Stack Management

- `make up` — Build and start `postgres`, `redis`, `api`, and `web`
- `make logs` — Follow Compose logs
- `make down` — Stop containers while preserving the `postgres_data` volume
- `docker compose down -v` — Stop containers and remove `postgres_data` (resets local DB)
