FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app/services/api

RUN pip install --no-cache-dir "uv==0.12.1"

COPY packages/github-client/pyproject.toml /app/packages/github-client/pyproject.toml
COPY packages/github-client/src /app/packages/github-client/src
COPY packages/shared-schemas/pyproject.toml /app/packages/shared-schemas/pyproject.toml
COPY packages/shared-schemas/src /app/packages/shared-schemas/src
COPY services/api/pyproject.toml services/api/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/services/api \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app/services/api

COPY --from=builder /app/.venv /app/.venv
COPY packages/github-client/pyproject.toml /app/packages/github-client/pyproject.toml
COPY packages/github-client/src /app/packages/github-client/src
COPY packages/shared-schemas/pyproject.toml /app/packages/shared-schemas/pyproject.toml
COPY packages/shared-schemas/src /app/packages/shared-schemas/src
COPY services/api/app ./app
COPY services/api/alembic.ini ./
COPY services/api/alembic ./alembic
COPY services/api/scripts ./scripts

RUN groupadd --system --gid 10001 appgroup \
    && useradd --system --uid 10001 --gid appgroup --home-dir /app --shell /usr/sbin/nologin appuser \
    && chown -R appuser:appgroup /app

USER appuser

EXPOSE 8000

CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
