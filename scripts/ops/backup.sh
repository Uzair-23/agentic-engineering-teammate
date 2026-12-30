#!/usr/bin/env bash
set -euo pipefail

# Encrypted PostgreSQL backup:
#   pg_dump (custom format) -> SHA-256 checksum -> age encryption -> rclone upload
#   Retention: 7 daily + 4 weekly backups
#   Note: Redis state and ephemeral sandboxes are intentionally NOT backed up.

COMPOSE_FILE="${COMPOSE_FILE:-/opt/agentic/app/docker-compose.prod.yml}"
ENV_FILE="${ENV_FILE:-/opt/agentic/env/staging.env}"
POSTGRES_DB="${POSTGRES_DB:-agentic_teammate}"
POSTGRES_MIGRATION_USER="${POSTGRES_MIGRATION_USER:-agentic_migrator}"
AGE_PUBLIC_KEY="${AGE_PUBLIC_KEY:?AGE_PUBLIC_KEY must be set}"
BACKUP_BUCKET="${BACKUP_BUCKET:?BACKUP_BUCKET must be set (e.g. remote:agentic-backups)}"
HEALTHCHECKS_PING_URL="${HEALTHCHECKS_PING_URL:-}"

TMP_DIR=$(mktemp -d)
cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

on_error() {
  if [[ -n "$HEALTHCHECKS_PING_URL" ]]; then
    curl -fsS -m 10 --retry 3 "${HEALTHCHECKS_PING_URL}/fail" >/dev/null || true
  fi
}
trap on_error ERR

if [[ -n "$HEALTHCHECKS_PING_URL" ]]; then
  curl -fsS -m 10 "${HEALTHCHECKS_PING_URL}/start" >/dev/null || true
fi

STAMP=$(date -u +%Y%m%dT%H%M%SZ)
DAY_OF_WEEK=$(date -u +%u) # 7 = Sunday
DUMP_FILE="${TMP_DIR}/${POSTGRES_DB}-${STAMP}.dump"
ENC_FILE="${DUMP_FILE}.age"
SHA_FILE="${ENC_FILE}.sha256"

docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE" exec -T postgres \
  pg_dump -U "$POSTGRES_MIGRATION_USER" -d "$POSTGRES_DB" -Fc > "$DUMP_FILE"

age -r "$AGE_PUBLIC_KEY" -o "$ENC_FILE" "$DUMP_FILE"
sha256sum "$ENC_FILE" | awk '{print $1}' > "$SHA_FILE"

rclone copyto "$ENC_FILE" "${BACKUP_BUCKET}/daily/${POSTGRES_DB}-${STAMP}.dump.age"
rclone copyto "$SHA_FILE" "${BACKUP_BUCKET}/daily/${POSTGRES_DB}-${STAMP}.dump.age.sha256"

if [[ "$DAY_OF_WEEK" == "7" ]]; then
  rclone copyto "$ENC_FILE" "${BACKUP_BUCKET}/weekly/${POSTGRES_DB}-${STAMP}.dump.age"
  rclone copyto "$SHA_FILE" "${BACKUP_BUCKET}/weekly/${POSTGRES_DB}-${STAMP}.dump.age.sha256"
fi

# Retention: 7 daily, 4 weekly (14 daily/weekly objects including .sha256)
rclone delete "${BACKUP_BUCKET}/daily" --min-age 7d
rclone delete "${BACKUP_BUCKET}/weekly" --min-age 28d

if [[ -n "$HEALTHCHECKS_PING_URL" ]]; then
  curl -fsS -m 10 --retry 3 "$HEALTHCHECKS_PING_URL" >/dev/null || true
fi

echo "Backup completed: ${POSTGRES_DB}-${STAMP}.dump.age"
