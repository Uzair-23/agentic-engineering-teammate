#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 || ( "$1" != "on" && "$1" != "off" ) ]]; then
  echo "Usage: $0 on|off" >&2
  exit 1
fi

APP_DIR="${APP_DIR:-/opt/agentic/app}"
COMPOSE_FILE="${COMPOSE_FILE:-${APP_DIR}/docker-compose.prod.yml}"
ENV_FILE="${ENV_FILE:-/opt/agentic/env/staging.env}"

if [[ "$1" == "on" ]]; then
  export NEW_TASKS_ENABLED=false
  echo "Enabling maintenance mode (NEW_TASKS_ENABLED=false)..."
else
  export NEW_TASKS_ENABLED=true
  echo "Disabling maintenance mode (NEW_TASKS_ENABLED=true)..."
fi

docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" up -d --no-deps api
