# API Service (`services/api`)

FastAPI backend for the **Agentic Software Engineering Teammate**. Handles configuration validation, database persistence (SQLAlchemy 2.0 async + PostgreSQL + Alembic), structured logging (`structlog`) with request-ID propagation and secret redaction, liveness/readiness probes, and versioned `/api/v1` task endpoints.

> **Phase 1 Auth Notice:** `get_current_user` in `app/api/deps.py` is an isolated Phase 1 placeholder that resolves the local user configured by `DEV_USER_EMAIL`. It will be replaced by GitHub/session authentication in Phase 2.

---

## How to Run

### Prerequisites

- Python `3.12` and `uv`
- PostgreSQL `16` and Redis `7` (or Docker Compose from the repository root)
- Root `.env` populated from `../../.env.example` (required keys: `ENVIRONMENT`, `LOG_LEVEL`, `DATABASE_URL`, `REDIS_URL`, `CORS_ORIGINS`, `DEV_USER_EMAIL`, plus `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` for Compose)

### Option A: Docker Compose (recommended for full stack)

From the repository root:

```bash
docker compose up -d --build
docker compose ps
```

Run migrations and seed placeholder Phase 1 dev data against the Compose database:

```bash
cd services/api
uv sync
DATABASE_URL="postgresql+asyncpg://<db-user>:<db-password>@127.0.0.1:${POSTGRES_HOST_PORT:-5432}/<db-name>" \
  uv run alembic upgrade head
```

### Option B: Local `uv` process (host)

From `services/api`:

```bash
uv sync
uv run alembic upgrade head
uv run python -m scripts.seed_dev_data
uv run uvicorn app.main:create_app --factory --reload --host 127.0.0.1 --port 8000
```

*(Ensure `DATABASE_URL` uses `@127.0.0.1:<port>` and `REDIS_URL` uses `redis://127.0.0.1:<port>/0` when running `uvicorn` outside Docker.)*

### Lint, Type Check, and Tests

From `services/api` (with Postgres and Redis reachable via `TEST_DATABASE_URL` / `TEST_REDIS_URL` or `DATABASE_URL` / `REDIS_URL`):

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy .
uv run pytest -v
```

---

## Interactive OpenAPI Documentation

When the API is running (default `http://127.0.0.1:8000`):

- **Swagger UI:** `http://127.0.0.1:8000/docs`
- **ReDoc:** `http://127.0.0.1:8000/redoc`
- **OpenAPI JSON schema:** `http://127.0.0.1:8000/openapi.json`

Every response also echoes `X-Request-ID` (validating short, safe inbound `X-Request-ID` headers or generating a new UUID4 hex ID).

---

## Endpoints

| Method | Path | Purpose | Status Codes |
|---|---|---|---|
| `GET` | `/health` | Dependency-free liveness probe | `200` |
| `GET` | `/ready` | Postgres (`SELECT 1`) and Redis (`PING`) readiness probe | `200`, `503` |
| `GET` | `/api/v1/me` | Current user profile (Phase 1 `DEV_USER_EMAIL` placeholder) | `200`, `401` |
| `GET` | `/api/v1/github/install-url` | Generate single-use HMAC-signed GitHub App install URL (flag-gated) | `200`, `401`, `404` |
| `GET` | `/api/v1/github/callback` | Verify state & installation, upsert connection, sync repos, redirect `302` (flag-gated) | `302`, `400`, `404` |
| `POST` | `/api/v1/github/installations/{id}/sync` | Manually resync repositories for an owned installation (flag-gated) | `200`, `401`, `404`, `429`, `502` |
| `POST` | `/api/v1/webhooks/github` | Verify `X-Hub-Signature-256`, dedupe `X-GitHub-Delivery`, process events (flag-gated) | `200`, `400`, `401`, `404`, `413`, `502` |
| `GET` | `/api/v1/repositories` | Paginated active repositories for user's non-deleted installations | `200`, `401` |
| `GET` | `/api/v1/repositories/{repository_id}/issues` | Paginated open/closed issues from GitHub excluding PRs (flag-gated) | `200`, `401`, `403`, `404`, `429`, `502` |
| `GET` | `/api/v1/repositories/{repository_id}/issues/{number}` | Issue detail and bounded comments with truncation flags (flag-gated) | `200`, `401`, `403`, `404`, `429`, `502` |
| `POST` | `/api/v1/tasks` | Idempotently validate issue (when enabled), create `Task`, `TaskRun`, `issue_snapshot`, and events | `201`, `200`, `400`, `401`, `403`, `404`, `422`, `429`, `502` |
| `GET` | `/api/v1/tasks` | Paginated tasks created by current user (newest first) | `200`, `401` |
| `GET` | `/api/v1/tasks/{task_id}` | Single task detail by UUID | `200`, `401`, `404` |
| `GET` | `/api/v1/tasks/{task_id}/events` | Paginated chronological `AgentEvent` timeline for a task | `200`, `401`, `404` |

---

## Request & Response Examples

### `GET /health`

```json
{
  "status": "ok"
}
```

### `GET /ready`

`200 OK` when both dependencies succeed within timeout:

```json
{
  "status": "ready",
  "checks": {
    "postgres": "ok",
    "redis": "ok"
  }
}
```

`503 Service Unavailable` when any dependency fails or times out:

```json
{
  "status": "not_ready",
  "checks": {
    "postgres": "ok",
    "redis": "error"
  }
}
```

### `GET /api/v1/me`

```json
{
  "id": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
  "email": "dev-user@example.com",
  "created_at": "2026-12-11T19:00:00Z",
  "updated_at": "2026-12-11T19:00:00Z"
}
```

*(Returns `401` if the placeholder dev user has not been seeded yet.)*

### `GET /api/v1/repositories?limit=20&offset=0`

```json
{
  "items": [
    {
      "id": "8a1c3f20-4c9a-4f42-9c8d-1f4e5a2b3c4d",
      "installation_id": "2c963f66-afa6-4562-b3fc-3fa85f645717",
      "owner": "dev-example-org",
      "name": "dev-sample-repo",
      "created_at": "2026-12-11T19:00:00Z",
      "updated_at": "2026-12-11T19:00:00Z"
    }
  ],
  "total": 1,
  "limit": 20,
  "offset": 0
}
```

### `POST /api/v1/tasks`

Requires header `Idempotency-Key` (`400 Bad Request` if missing or blank). Does not enqueue background jobs or call any LLM.

**Request:**

```http
POST /api/v1/tasks HTTP/1.1
Content-Type: application/json
Idempotency-Key: issue-42-attempt-1

{
  "repository_id": "8a1c3f20-4c9a-4f42-9c8d-1f4e5a2b3c4d",
  "issue_number": 42
}
```

**Response (`201 Created` on first request, `200 OK` on replay with the same `Idempotency-Key`):**

```json
{
  "id": "e1b2c3d4-1111-4222-8333-444455556666",
  "repository_id": "8a1c3f20-4c9a-4f42-9c8d-1f4e5a2b3c4d",
  "issue_number": 42,
  "status": "CREATED",
  "current_stage": "created",
  "failure_reason": null,
  "created_by": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
  "idempotency_key": "issue-42-attempt-1",
  "created_at": "2026-12-11T19:05:00Z",
  "updated_at": "2026-12-11T19:05:00Z"
}
```

### `GET /api/v1/tasks?limit=20&offset=0`

Returns `PaginatedResponse[TaskRead]` ordered newest first (`created_at DESC, id DESC`):

```json
{
  "items": [
    {
      "id": "e1b2c3d4-1111-4222-8333-444455556666",
      "repository_id": "8a1c3f20-4c9a-4f42-9c8d-1f4e5a2b3c4d",
      "issue_number": 42,
      "status": "CREATED",
      "current_stage": "created",
      "failure_reason": null,
      "created_by": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
      "idempotency_key": "issue-42-attempt-1",
      "created_at": "2026-12-11T19:05:00Z",
      "updated_at": "2026-12-11T19:05:00Z"
    }
  ],
  "total": 1,
  "limit": 20,
  "offset": 0
}
```

### `GET /api/v1/tasks/{task_id}`

Returns a single `TaskRead` object (`200 OK`), or `404 Not Found`:

```json
{
  "detail": "Task not found"
}
```

### `GET /api/v1/tasks/{task_id}/events?limit=50&offset=0`

Returns chronological `AgentEvent` entries (`200 OK`), or `404 Not Found` if the task does not exist:

```json
{
  "items": [
    {
      "id": "9f8e7d6c-2222-4333-8444-555566667777",
      "run_id": "a1b2c3d4-3333-4444-8555-666677778888",
      "agent": "api",
      "event_type": "task_created",
      "payload": {
        "task_id": "e1b2c3d4-1111-4222-8333-444455556666",
        "repository_id": "8a1c3f20-4c9a-4f42-9c8d-1f4e5a2b3c4d",
        "issue_number": 42
      },
      "created_at": "2026-12-11T19:05:00Z"
    }
  ],
  "total": 1,
  "limit": 50,
  "offset": 0
}
```
