#!/usr/bin/env bash
set -euo pipefail

BASE_URL="${BASE_URL:?BASE_URL must be set (e.g. https://staging.example.com)}"

echo "1. Checking /health..."
curl -fsS "${BASE_URL}/health" | grep -q '"status"'

echo "2. Checking /login page is reachable..."
login_code=$(curl -s -o /dev/null -w "%{http_code}" "${BASE_URL}/login")
[[ "$login_code" == "200" ]] || { echo "FAIL: /login returned $login_code"; exit 1; }

echo "3. Checking webhook rejects invalid signature..."
wh_code=$(curl -s -o /dev/null -w "%{http_code}" -X POST "${BASE_URL}/api/v1/webhooks/github" \
  -H "Content-Type: application/json" \
  -H "X-Hub-Signature-256: sha256=deadbeef" \
  -d '{"zen":"test"}')
[[ "$wh_code" == "401" || "$wh_code" == "403" ]] || { echo "FAIL: webhook returned $wh_code"; exit 1; }

echo "4. Checking security headers..."
headers=$(curl -sI "${BASE_URL}/login")
echo "$headers" | grep -qi "strict-transport-security" || { echo "FAIL: missing HSTS"; exit 1; }
echo "$headers" | grep -qi "x-content-type-options: nosniff" || { echo "FAIL: missing X-Content-Type-Options"; exit 1; }
echo "$headers" | grep -qi "x-frame-options: DENY" || { echo "FAIL: missing X-Frame-Options"; exit 1; }

echo "5. Checking /metrics and /docs are NOT public..."
metrics_code=$(curl -s -o /dev/null -w "%{http_code}" "${BASE_URL}/metrics")
[[ "$metrics_code" == "404" || "$metrics_code" == "403" ]] || { echo "FAIL: /metrics returned $metrics_code"; exit 1; }
docs_code=$(curl -s -o /dev/null -w "%{http_code}" "${BASE_URL}/docs")
[[ "$docs_code" == "404" ]] || { echo "FAIL: /docs returned $docs_code"; exit 1; }

echo "6. Checking task creation is rejected without a session..."
task_code=$(curl -s -o /dev/null -w "%{http_code}" -X POST "${BASE_URL}/api/v1/tasks" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: smoke-test-unauth" \
  -d '{"repository_id":"00000000-0000-0000-0000-000000000001","issue_number":1}')
[[ "$task_code" == "401" ]] || { echo "FAIL: unauthenticated POST /api/v1/tasks returned $task_code"; exit 1; }

echo "ALL STAGING SMOKE CHECKS PASSED."
