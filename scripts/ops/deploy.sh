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

echo "Waiting for api, web, and caddy to become healthy..."
deadline=$((SECONDS + 120))
while (( SECONDS < deadline )); do
  unhealthy=0
  for svc in api web caddy; do
    status=$(docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" ps --format json "$svc" \
      | python3 -c "import json,sys; d=json.loads(sys.stdin.read()); print(d.get('Health',''))" 2>/dev/null || true)
    if [[ "$status" != "healthy" ]]; then
      unhealthy=1
      break
    fi
  done
  if [[ "$unhealthy" -eq 0 ]]; then
    break
  fi
  sleep 3
done

if [[ -z "${BASE_URL:-}" ]]; then
  app_domain=$(grep -E '^APP_DOMAIN=' "$ENV_FILE" | head -n1 | cut -d= -f2- | tr -d '"' | tr -d "'")
  export BASE_URL="https://${app_domain}"
fi

"${APP_DIR}/scripts/ops/smoke-staging.sh"
echo "Deploy succeeded for IMAGE_TAG=${IMAGE_TAG}"
