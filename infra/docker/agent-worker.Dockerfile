FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app/services/agent-worker

RUN pip install --no-cache-dir "uv==0.12.1"

COPY packages/github-client/pyproject.toml /app/packages/github-client/pyproject.toml
COPY packages/github-client/src /app/packages/github-client/src
COPY packages/repo-tools/pyproject.toml /app/packages/repo-tools/pyproject.toml
COPY packages/repo-tools/src /app/packages/repo-tools/src
COPY packages/shared-schemas/pyproject.toml /app/packages/shared-schemas/pyproject.toml
COPY packages/shared-schemas/src /app/packages/shared-schemas/src
COPY services/api/pyproject.toml /app/services/api/pyproject.toml
COPY services/api/app /app/services/api/app
COPY services/sandbox-worker/pyproject.toml /app/services/sandbox-worker/pyproject.toml
COPY services/sandbox-worker/checkout /app/services/sandbox-worker/checkout
COPY services/agent-worker/pyproject.toml services/agent-worker/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/services/agent-worker \
    PATH="/app/.venv/bin:$PATH"

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates ripgrep \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app/services/agent-worker

COPY --from=builder /app/.venv /app/.venv
COPY packages/github-client/pyproject.toml /app/packages/github-client/pyproject.toml
COPY packages/github-client/src /app/packages/github-client/src
COPY packages/repo-tools/pyproject.toml /app/packages/repo-tools/pyproject.toml
COPY packages/repo-tools/src /app/packages/repo-tools/src
COPY packages/shared-schemas/pyproject.toml /app/packages/shared-schemas/pyproject.toml
COPY packages/shared-schemas/src /app/packages/shared-schemas/src
COPY services/api/pyproject.toml /app/services/api/pyproject.toml
COPY services/api/app /app/services/api/app
COPY services/sandbox-worker/pyproject.toml /app/services/sandbox-worker/pyproject.toml
COPY services/sandbox-worker/checkout /app/services/sandbox-worker/checkout
COPY services/agent-worker/core ./core
COPY services/agent-worker/graphs ./graphs
COPY services/agent-worker/llm ./llm
COPY services/agent-worker/policies ./policies
COPY services/agent-worker/prompts ./prompts
COPY services/agent-worker/state ./state
COPY services/agent-worker/tools ./tools
COPY services/agent-worker/worker ./worker

RUN chmod 0755 /app/services/sandbox-worker/checkout/git_askpass.py \
    && groupadd --system --gid 10003 workergroup \
    && useradd --system --uid 10003 --gid workergroup --home-dir /app --shell /usr/sbin/nologin workeruser \
    && mkdir -p /workspace \
    && chown -R workeruser:workergroup /app /workspace

USER workeruser

CMD ["celery", "-A", "worker.celery_app", "worker", "--loglevel=info", "--concurrency=1"]
