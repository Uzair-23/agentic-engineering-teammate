FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_NO_CACHE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/sandbox-venv

WORKDIR /build

RUN pip install --no-cache-dir "uv==0.12.1"

COPY packages/repo-tools /build/packages/repo-tools

RUN uv venv /opt/sandbox-venv \
    && uv pip install --no-cache --python /opt/sandbox-venv/bin/python \
        /build/packages/repo-tools \
        "pytest>=8.3.0,<9.0.0" \
        "ruff>=0.8.0,<1.0.0"

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/sandbox-venv/bin:$PATH" \
    HOME="/tmp" \
    GIT_CONFIG_GLOBAL="/dev/null" \
    GIT_CONFIG_NOSYSTEM="1" \
    RUFF_CACHE_DIR="/tmp/.ruff_cache"

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ripgrep ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && rm -rf /root/.cache

COPY --from=builder /opt/sandbox-venv /opt/sandbox-venv

RUN groupadd --system --gid 10001 sandbox \
    && useradd --system --uid 10001 --gid 10001 --home-dir /tmp --shell /usr/sbin/nologin sandbox \
    && mkdir -p /workspace \
    && chown -R sandbox:sandbox /workspace /opt/sandbox-venv

WORKDIR /workspace

USER 10001:10001

CMD ["sleep", "infinity"]
