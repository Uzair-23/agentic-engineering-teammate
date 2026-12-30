#!/usr/bin/env bash
set -euo pipefail

SECRETS_DIR="${SECRETS_DIR:-/opt/agentic/secrets}"
ENV_FILE="${ENV_FILE:-/opt/agentic/env/staging.env}"

REQUIRED_SECRETS=(
  "github-app.pem"
  "postgres_migrator_password"
  "postgres_app_password"
  "redis_password"
  "groq_api_key"
  "github_app_client_secret"
  "github_webhook_secret"
  "state_signing_secret"
  "sandbox_api_token"
  "metrics_token"
  "grafana_cloud_api_key"
  "eval_service_token"
)

if [[ ! -d "$SECRETS_DIR" ]]; then
  echo "ERROR: Secrets directory does not exist: $SECRETS_DIR" >&2
  exit 1
fi

dir_mode=$(stat -c "%a" "$SECRETS_DIR")
if [[ "$dir_mode" != "700" ]]; then
  echo "ERROR: $SECRETS_DIR must have mode 700 (found $dir_mode)" >&2
  exit 1
fi

if [[ ! -f "$ENV_FILE" ]]; then
  echo "ERROR: Environment file does not exist: $ENV_FILE" >&2
  exit 1
fi

env_mode=$(stat -c "%a" "$ENV_FILE")
if [[ "$env_mode" != "600" ]]; then
  echo "ERROR: $ENV_FILE must have mode 600 (found $env_mode)" >&2
  exit 1
fi

for secret in "${REQUIRED_SECRETS[@]}"; do
  path="${SECRETS_DIR}/${secret}"
  if [[ ! -f "$path" ]]; then
    echo "ERROR: Missing required secret file: $path" >&2
    exit 1
  fi
  mode=$(stat -c "%a" "$path")
  if [[ "$mode" != "600" ]]; then
    echo "ERROR: Secret file $path must have mode 600 (found $mode)" >&2
    exit 1
  fi
  if [[ "$secret" != "eval_service_token" && ! -s "$path" ]]; then
    echo "ERROR: Secret file $path must not be empty" >&2
    exit 1
  fi
done

echo "OK: Secrets directory and env file permissions verified."
