#!/usr/bin/env bash
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/agentic/app}"
COMPOSE_FILE="${COMPOSE_FILE:-${APP_DIR}/docker-compose.prod.yml}"
ENV_FILE="${ENV_FILE:-/opt/agentic/env/staging.env}"

"${APP_DIR}/scripts/ops/check-secrets.sh"

cd "$APP_DIR"

if [[ $# -ge 1 && "$1" != "--previous-commit" ]]; then
  export IMAGE_TAG="$1"
  docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" up -d --no-build --remove-orphans
else
  git checkout HEAD~1
  export IMAGE_TAG="${IMAGE_TAG:-rollback-$(date -u +%Y%m%d%H%M%S)}"
  docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" build
  docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" up -d --remove-orphans
fi

if [[ -z "${BASE_URL:-}" ]]; then
  app_domain=$(grep -E '^APP_DOMAIN=' "$ENV_FILE" | head -n1 | cut -d= -f2- | tr -d '"' | tr -d "'")
  export BASE_URL="https://${app_domain}"
fi

"${APP_DIR}/scripts/ops/smoke-staging.sh"
echo "Rollback succeeded for IMAGE_TAG=${IMAGE_TAG}"
