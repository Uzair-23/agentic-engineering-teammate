FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/services/sandbox-worker \
    HOME="/tmp" \
    GIT_CONFIG_GLOBAL="/dev/null" \
    GIT_CONFIG_NOSYSTEM="1"

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && rm -rf /root/.cache

WORKDIR /app/services/sandbox-worker

COPY services/sandbox-worker/checkout/git_askpass.py ./checkout/git_askpass.py
COPY services/sandbox-worker/checkout/oneshot.py ./checkout/oneshot.py

RUN chmod 0755 /app/services/sandbox-worker/checkout/git_askpass.py \
    && groupadd --system --gid 10001 sandbox \
    && useradd --system --uid 10001 --gid 10001 --home-dir /tmp --shell /usr/sbin/nologin sandbox \
    && mkdir -p /workspace \
    && chown -R sandbox:sandbox /app /workspace

USER 10001:10001

ENTRYPOINT ["python", "-m", "checkout.oneshot"]
