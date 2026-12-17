FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app/services/sandbox-worker

RUN pip install --no-cache-dir "uv==0.12.1"

COPY packages/github-client/pyproject.toml /app/packages/github-client/pyproject.toml
COPY packages/github-client/src /app/packages/github-client/src
COPY packages/repo-tools/pyproject.toml /app/packages/repo-tools/pyproject.toml
COPY packages/repo-tools/src /app/packages/repo-tools/src
COPY packages/shared-schemas/pyproject.toml /app/packages/shared-schemas/pyproject.toml
COPY packages/shared-schemas/src /app/packages/shared-schemas/src
COPY services/sandbox-worker/pyproject.toml services/sandbox-worker/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/services/sandbox-worker \
    PATH="/app/.venv/bin:$PATH"

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && rm -rf /root/.cache

WORKDIR /app/services/sandbox-worker

COPY --from=builder /app/.venv /app/.venv
COPY packages/github-client/pyproject.toml /app/packages/github-client/pyproject.toml
COPY packages/github-client/src /app/packages/github-client/src
COPY packages/repo-tools/pyproject.toml /app/packages/repo-tools/pyproject.toml
COPY packages/repo-tools/src /app/packages/repo-tools/src
COPY packages/shared-schemas/pyproject.toml /app/packages/shared-schemas/pyproject.toml
COPY packages/shared-schemas/src /app/packages/shared-schemas/src
COPY services/sandbox-worker/checkout ./checkout
COPY services/sandbox-worker/runner ./runner

RUN chmod 0755 /app/services/sandbox-worker/checkout/git_askpass.py

EXPOSE 8090

CMD ["uvicorn", "runner.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8090"]
