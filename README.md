# Agentic Software Engineering Teammate

An AI software-engineering teammate for Python (`3.11–3.12`) + `pytest` repositories. Given a GitHub issue, it investigates the codebase with verified code evidence, proposes a structured implementation plan for human approval, applies edits inside an isolated Docker sandbox, runs permitted tests with deterministic classification and bounded repair, reviews its own diff, and opens a **draft pull request** for final human review.

**Its output is a reviewable branch and draft pull request—it never merges pull requests automatically or deploys to production.**

---

## Architecture & How It Works

The system separates the web UI, API server, LangGraph agent worker, and code-execution sandbox into distinct services with strict trust boundaries:

```mermaid
flowchart LR
    User["Developer (Browser)"] -->|HTTPS / SSE| Web["apps/web (Next.js)"]
    Web -->|REST + SSE| API["services/api (FastAPI)"]
    API <--> DB[("PostgreSQL\nState, Artifacts, Checkpoints")]
    API <--> Redis[("Redis\nQueue, Locks, Pub/Sub")]
    Redis --> Worker["services/agent-worker\n(Celery + LangGraph)"]
    Beat["celery-beat\n(Watchdog & Sweeps)"] --> Redis
    Worker <--> DB
    Worker -->|All LLM Calls| Router["LLMRouter (Groq API)"]
    Worker -->|HTTP + Bearer Token| SbxMgr["services/sandbox-manager\n(Docker Socket Owner)"]
    SbxMgr -->|Ephemeral Checkout\nGIT_ASKPASS| GH["GitHub API / Git"]
    SbxMgr -->|network_mode=none\nUID 10001, RO Root| Sandbox["Coding Sandbox Container"]
    Worker -->|Approved Final Review Only| GH
```

### End-to-End Execution Cycle

1. **Task Ingestion (`services/api`)**: A task is created from a GitHub issue (via the dashboard or webhook). The API persists a durable `Task` + `TaskRun` record in PostgreSQL, enqueues work in Redis, and returns immediately without holding an HTTP request open.
2. **Investigation & Planning (`services/agent-worker`)**:
   - **Understand Issue & Repo Recon**: Fetches a shallow checkout, extracts issue details (treated as untrusted data), and indexes repository files/symbols.
   - **Evidence Collection & Verification**: Searches and reads targeted code slices; every claim in the `InvestigationReport` is verified against real file contents and line ranges.
   - **Plan Creation & Validation**: Generates a structured `ImplementationPlan` (`files_to_change`, `tests`, `test_commands`) validated locally against path traversal, denylists, and scope caps.
3. **Human Plan Approval Gate**: Execution pauses at a durable LangGraph checkpoint (`AWAITING_PLAN_APPROVAL`). No code-editing step can run until a human approves the plan in the dashboard.
4. **Isolated Sandbox Coding (`services/sandbox-worker`)**:
   - `sandbox-manager` creates an ephemeral container (`network_mode=none`, non-root UID `10001`, read-only root filesystem, dropped capabilities, zero secrets).
   - Edits are constrained to the approved plan's `allowed_paths`, applied atomically, and checked with static tools (`ruff`, `compileall`) and secret scanning.
5. **Deterministic Testing & Bounded Repair**:
   - Runs baseline tests (on the unmodified base commit), relevant tests, and the broad `pytest` suite using fixed command templates—never raw shell strings.
   - Failures are classified deterministically (`pre_existing`, `flaky`, `regression`, `new_test_failure`, `environment_failure`).
   - Up to `REPAIR_MAX_ATTEMPTS` (default `2`) bounded repair attempts may fix regressions **only within the approved file scope**; out-of-scope failures stop and escalate to human review.
6. **Self-Review & Human Final Review Gate**:
   - Reviews the verified diff against the issue and test results, then pauses at `AWAITING_HUMAN_REVIEW`.
   - The dashboard shows the verification verdict, diff, test results, and a deterministic plain-text preview of the draft PR.
7. **Draft Pull Request (`GITHUB_WRITE_ENABLED=true`)**:
   - Only after explicit human final approval (verified by canonical approval hashes) does the worker push a new branch and open a **draft** pull request (`draft=true`) built deterministically from verified artifacts.

### Key Design Boundaries

- **No untrusted code on the API or worker**: Only `sandbox-manager` mounts `/var/run/docker.sock`. Coding containers run with `network_mode=none` and zero credentials.
- **Single LLM gateway**: Every model call routes through `LLMRouter` (`services/agent-worker/llm/`), which enforces request size limits (`LLM_MAX_REQUEST_TOKENS`), per-task token budgets (`TASK_TOKEN_BUDGET`), rate-limit backoff, and usage logging.
- **Durable & reconstructable**: Every state transition, tool call, approval, and artifact is stored in PostgreSQL and streamed live to the UI via resumable SSE (`agent_events.seq` + Redis Pub/Sub).

---

## Repository Layout

- `apps/web/` — Next.js (strict TypeScript, App Router, Tailwind CSS) dashboard (`/`, `/repositories`, `/repositories/[id]`, `/tasks`, `/tasks/[id]`) with live SSE updates
- `services/api/` — FastAPI backend, SQLAlchemy 2.0 async models, Alembic migrations, auth/CSRF, webhooks, SSE streams, and `/api/v1` endpoints (see [services/api/README.md](services/api/README.md))
- `services/agent-worker/` — LangGraph workflow (`investigation`, `coding`, `testing`, `verification`, `publish`), `LLMRouter`, policies, and Celery worker + `celery-beat` watchdogs
- `services/sandbox-worker/` — `sandbox-manager` service managing ephemeral checkout and coding/test containers
- `packages/shared-schemas/` — Shared strict Pydantic schemas (`InvestigationReport`, `ImplementationPlan`, `TestRunResult`, `VerificationResult`, `FailureReason`)
- `packages/github-client/` — Framework-free GitHub App & REST API client (`httpx`, `PyJWT[crypto]`, `pydantic`)
- `packages/repo-tools/` — Bounded, path-validated repository inspection and search tools
- `infra/docker/` & `infra/egress_proxy/` — Non-root Dockerfiles and allowlisted egress proxy for optional sandbox dependency installation
- `evaluation/` — Curated issue benchmark, offline mocked test suite, and live evaluation harness
- `.github/workflows/` — CI (`ci.yml`) and security checks (`security.yml`)

---

## Prerequisites

- Docker Desktop / Docker Compose (`postgres:16-alpine`, `redis:7-alpine`)
- Python `3.12` and `uv`
- Node.js `22` and `npm`
- GNU `make` (optional; all `Makefile` targets wrap standard `cd ... && ...` and `docker compose` commands)

---

## Local Setup

### 1. Configure environment variables

Copy `.env.example` to `.env` and replace the placeholder values (`<...>`) with your local values (never commit `.env`):

```bash
cp .env.example .env
```

Key variables in `.env`:
- **LLM:** `GROQ_API_KEY`, `LLM_PRIMARY_PROVIDER=groq`, `LLM_PRIMARY_MODEL=openai/gpt-oss-120b`, `LLM_MAX_REQUEST_TOKENS=6000`, `TASK_TOKEN_BUDGET=30000`, `LLM_FALLBACK_ENABLED=false`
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

---

## GitHub App Setup (Optional)

Keep `GITHUB_INTEGRATION_ENABLED=false` until you have configured a GitHub App and local secret files. Never commit real secrets, webhook secrets, or `.pem` files.

1. **Create a GitHub App** with **read-only** repository permissions initially:
   - **Repository permissions:** `Contents: Read-only`, `Issues: Read-only`, `Metadata: Read-only`
   - **Account permissions:** None
   - **Subscribe to events:** `Installation`, `Installation repositories` (and optionally `Issues`)
2. **Configure URLs** in the GitHub App settings:
   - **Setup URL:** `http://localhost:8000/api/v1/github/callback`
   - **Webhook URL:** `<your-smee-or-tunnel-url>/api/v1/webhooks/github` (for local development, create a channel at `https://smee.io` and forward it to `http://127.0.0.1:8000/api/v1/webhooks/github`)
   - **Webhook secret:** generate a strong random string (`>= 16` chars) and set `GITHUB_WEBHOOK_SECRET` in `.env`
3. **Place the private key file**:
   - Save the downloaded `.pem` file on the host at `./secrets/github-app.pem` (gitignored and excluded by `.dockerignore`).
   - Compose mounts `./secrets/github-app.pem` read-only at `/run/secrets/github-app.pem`; set `GITHUB_APP_PRIVATE_KEY_PATH=/run/secrets/github-app.pem` in `.env`.
4. **Update `.env`** from [.env.example](.env.example):
   - Set `GITHUB_INTEGRATION_ENABLED=true`, `GITHUB_APP_ID=<app-id>`, `GITHUB_APP_SLUG=<app-slug>`, `GITHUB_WEBHOOK_SECRET=<webhook-secret>`, `STATE_SIGNING_SECRET=<random-32+-char-secret>`, and `WEB_BASE_URL=http://localhost:3000`.
5. **Forward local webhooks with `smee`:**
   ```bash
   export SMEE_URL="https://smee.io/<channel-id>"
   make smee
   # Run the printed npx smee-client command in a separate terminal
   ```

### Enabling Draft Pull Request Creation

By default, external GitHub writes are disabled (`GITHUB_WRITE_ENABLED=false`). To enable branch and **draft** PR creation on a repository you control:

1. **Update GitHub App permissions** (**Permissions & events**):
   - **Contents:** `Read and write`
   - **Pull requests:** `Read and write`
   - **Issues:** `Read-only`
   - **Metadata:** `Read-only`
   - Subscribe to **Pull request** events so PR state changes sync back to the dashboard.
2. **Accept the updated permissions** on the GitHub App installation (**Installations -> Configure -> Review new permissions -> Accept**). Otherwise publishing stops safely with `GITHUB_PERMISSION_NOT_GRANTED`.
3. **Enable the write kill switch** in your local `.env`:
   ```env
   GITHUB_WRITE_ENABLED=true
   ```
4. **Approve in the dashboard**: On `/tasks/<task-id>`, click **Approve and create draft PR** and confirm. The worker verifies the approval hashes, creates the branch and commit via Git Data APIs, opens a **draft** pull request (`draft=true`), and links it to `/tasks/<task-id>/report`.

---

## Running Checks & Evaluation

With `TEST_DATABASE_URL` and `TEST_REDIS_URL` pointing to your running Compose Postgres and Redis on `127.0.0.1`, run all checks from the repo root:

```bash
make check
```

Or per service:

- **API (`services/api`):**
  ```bash
  cd services/api && uv run ruff check . && uv run ruff format --check . && uv run mypy . && uv run pytest -v
  ```
- **Agent Worker (`services/agent-worker`, mocked SDK/fakes):**
  ```bash
  cd services/agent-worker && uv run ruff check . && uv run ruff format --check . && uv run mypy . && uv run pytest -v
  ```
- **Sandbox Worker (`services/sandbox-worker`, mocked Docker & local bare repo):**
  ```bash
  cd services/sandbox-worker && uv run ruff check . && uv run ruff format --check . && uv run mypy . && uv run pytest -v -m "not docker"
  ```
- **GitHub Client (`packages/github-client`, `MockTransport`):**
  ```bash
  cd packages/github-client && uv run ruff check . && uv run ruff format --check . && uv run mypy . && uv run pytest -v
  ```
- **Repo Tools (`packages/repo-tools`):**
  ```bash
  cd packages/repo-tools && uv run ruff check . && uv run ruff format --check . && uv run mypy . && uv run pytest -v
  ```
- **Shared Schemas (`packages/shared-schemas`):**
  ```bash
  cd packages/shared-schemas && uv run ruff check . && uv run ruff format --check . && uv run mypy . && uv run pytest -v
  ```
- **Frontend (`apps/web`):**
  ```bash
  cd apps/web && npm run lint && npm run typecheck && npm test && npm run build
  ```
- **Evaluation Suite (`evaluation/`):**
  - Offline unit tests (mocked LLMs):
    ```bash
    cd services/agent-worker && uv run ruff check ../../evaluation && uv run ruff format --check ../../evaluation && uv run mypy ../../evaluation && uv run pytest -v ../../evaluation/investigation/tests
    ```
  - Live evaluation against a synced sample repository (set `EVAL_REPO_FULL_NAME=<owner>/<repo>` in `.env`; outputs land in gitignored `eval-results/`):
    ```bash
    make eval EVAL_ARGS="--dry-run"
    make eval EVAL_ARGS="--limit 2 --cases c1-precise,c6-vague"
    make eval-plan EVAL_ARGS="--dry-run"
    make eval-code EVAL_ARGS="--dry-run"
    make eval-verify EVAL_ARGS="--dry-run"
    make eval-e2e EVAL_ARGS="--dry-run"
    ```

---

## Stack Management

- `make up` — Build and start local services
- `make logs` — Follow Compose logs
- `make down` — Stop containers while preserving the `postgres_data` volume
- `docker compose down -v` — Stop containers and remove `postgres_data` (resets local DB)
