#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <previous-image-tag>" >&2
  exit 1
fi

APP_DIR="${APP_DIR:-/opt/agentic/app}"
COMPOSE_FILE="${COMPOSE_FILE:-${APP_DIR}/docker-compose.prod.yml}"
ENV_FILE="${ENV_FILE:-/opt/agentic/env/staging.env}"
export IMAGE_TAG="$1"

"${APP_DIR}/scripts/ops/check-secrets.sh"

docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" up -d --no-build --remove-orphans
"${APP_DIR}/scripts/ops/smoke-staging.sh"
echo "Rollback succeeded to IMAGE_TAG=${IMAGE_TAG}"
