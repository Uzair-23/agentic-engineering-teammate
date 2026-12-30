#!/usr/bin/env bash
set -euo pipefail

# Restore an encrypted PostgreSQL backup into a target/scratch database
# and run sanity queries to verify durability.

if [[ $# -lt 2 ]]; then
  echo "Usage: $0 <remote-backup-path.dump.age> <age-identity-file> [target-db]" >&2
  exit 1
fi

REMOTE_PATH="$1"
AGE_IDENTITY="$2"
TARGET_DB="${3:-agentic_restore_drill}"
COMPOSE_FILE="${COMPOSE_FILE:-/opt/agentic/app/docker-compose.prod.yml}"
ENV_FILE="${ENV_FILE:-/opt/agentic/env/staging.env}"
POSTGRES_MIGRATION_USER="${POSTGRES_MIGRATION_USER:-agentic_migrator}"

TMP_DIR=$(mktemp -d)
cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

ENC_FILE="${TMP_DIR}/backup.dump.age"
SHA_FILE="${ENC_FILE}.sha256"
DUMP_FILE="${TMP_DIR}/backup.dump"

rclone copyto "$REMOTE_PATH" "$ENC_FILE"
rclone copyto "${REMOTE_PATH}.sha256" "$SHA_FILE"

EXPECTED_SHA=$(cat "$SHA_FILE")
ACTUAL_SHA=$(sha256sum "$ENC_FILE" | awk '{print $1}')
if [[ "$EXPECTED_SHA" != "$ACTUAL_SHA" ]]; then
  echo "ERROR: SHA-256 checksum mismatch! Expected $EXPECTED_SHA, got $ACTUAL_SHA" >&2
  exit 1
fi

age -d -i "$AGE_IDENTITY" -o "$DUMP_FILE" "$ENC_FILE"

docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" exec -T postgres \
  psql -U "$POSTGRES_MIGRATION_USER" -d postgres -c "DROP DATABASE IF EXISTS \"${TARGET_DB}\";"
docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" exec -T postgres \
  psql -U "$POSTGRES_MIGRATION_USER" -d postgres -c "CREATE DATABASE \"${TARGET_DB}\";"

docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" exec -T postgres \
  pg_restore -U "$POSTGRES_MIGRATION_USER" -d "$TARGET_DB" --no-owner < "$DUMP_FILE"

echo "Running sanity queries against ${TARGET_DB}..."
docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" exec -T postgres \
  psql -U "$POSTGRES_MIGRATION_USER" -d "$TARGET_DB" -c \
  "SELECT 'users' AS tbl, count(*) FROM users UNION ALL SELECT 'tasks', count(*) FROM tasks UNION ALL SELECT 'audit_log', count(*) FROM audit_log;"

echo "Restore drill completed successfully into ${TARGET_DB}."
