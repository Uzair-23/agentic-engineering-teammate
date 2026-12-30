#!/usr/bin/env bash
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/agentic/app}"
COMPOSE_FILE="${COMPOSE_FILE:-${APP_DIR}/docker-compose.prod.yml}"
ENV_FILE="${ENV_FILE:-/opt/agentic/env/staging.env}"
IMAGE_TAG="${IMAGE_TAG:-$(date -u +%Y%m%d%H%M%S)}"

export IMAGE_TAG

"${APP_DIR}/scripts/ops/check-secrets.sh"

cd "$APP_DIR"
git pull --ff-only
docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" build
docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" run --rm migrate
docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" up -d --remove-orphans

"${APP_DIR}/scripts/ops/smoke-staging.sh"
echo "Deploy succeeded for IMAGE_TAG=${IMAGE_TAG}"
