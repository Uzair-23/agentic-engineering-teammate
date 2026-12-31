#!/usr/bin/env bash
set -euo pipefail

BASE_URL="${BASE_URL:?BASE_URL must be set (e.g. https://65-2-18-20.sslip.io)}"

echo "1. Checking HTTPS reachable and basic auth required on /..."
root_code=$(curl -sS -o /dev/null -w "%{http_code}" "${BASE_URL}/")
[[ "$root_code" == "401" ]] || { echo "FAIL: / without auth returned $root_code (expected 401)"; exit 1; }

echo "2. Checking webhook bypasses basic auth and rejects invalid signature with 401..."
wh_headers=$(mktemp)
wh_code=$(curl -sS -D "$wh_headers" -o /dev/null -w "%{http_code}" -X POST "${BASE_URL}/api/v1/webhooks/github" \
  -H "Content-Type: application/json" \
  -H "X-Hub-Signature-256: sha256=deadbeef" \
  -d '{"zen":"test"}')
if grep -qi '^www-authenticate: *basic' "$wh_headers"; then
  rm -f "$wh_headers"
  echo "FAIL: webhook was blocked by Caddy basic auth"
  exit 1
fi
rm -f "$wh_headers"
[[ "$wh_code" == "401" ]] || { echo "FAIL: webhook returned $wh_code (expected 401)"; exit 1; }

echo "3. Checking /docs and /metrics are unreachable (404)..."
metrics_code=$(curl -sS -o /dev/null -w "%{http_code}" "${BASE_URL}/metrics")
[[ "$metrics_code" == "404" ]] || { echo "FAIL: /metrics returned $metrics_code (expected 404)"; exit 1; }
docs_code=$(curl -sS -o /dev/null -w "%{http_code}" "${BASE_URL}/docs")
[[ "$docs_code" == "404" ]] || { echo "FAIL: /docs returned $docs_code (expected 404)"; exit 1; }

echo "4. Checking HSTS and security headers..."
headers=$(curl -sSI "${BASE_URL}/")
echo "$headers" | grep -qi "strict-transport-security" || { echo "FAIL: missing HSTS"; exit 1; }
echo "$headers" | grep -qi "x-content-type-options: nosniff" || { echo "FAIL: missing X-Content-Type-Options"; exit 1; }
echo "$headers" | grep -qi "x-frame-options: DENY" || { echo "FAIL: missing X-Frame-Options"; exit 1; }

if [[ -n "${BASIC_AUTH_USER:-}" && -n "${BASIC_AUTH_PASS:-}" ]]; then
  echo "5. Checking authenticated /health and /login..."
  curl -fsS -u "${BASIC_AUTH_USER}:${BASIC_AUTH_PASS}" "${BASE_URL}/health" | grep -q '"status"'
  login_code=$(curl -sS -u "${BASIC_AUTH_USER}:${BASIC_AUTH_PASS}" -o /dev/null -w "%{http_code}" "${BASE_URL}/login")
  [[ "$login_code" == "200" ]] || { echo "FAIL: /login returned $login_code"; exit 1; }
fi

echo "ALL STAGING SMOKE CHECKS PASSED."
