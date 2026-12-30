# Security and Reliability Checklist

Honest status against every item in Phase 9 of `docs/implementation_plan.md`.

## Reliability Work

| Item | Status | Evidence | Residual Risk |
|---|---|---|---|
| Retry transient provider & GitHub failures with backoff | **done** | `services/agent-worker/llm/router.py`, `packages/github-client/`, `services/agent-worker/tests/test_router.py` | Long upstream outages still exhaust bounded retries and fail cleanly. |
| Idempotency keys for task creation & external side effects | **done** | `POST /api/v1/tasks` (`Idempotency-Key`), `pull_requests.task_id` unique constraint, `services/api/tests/test_task_ingestion.py` | Caller must supply a stable `Idempotency-Key` per logical request. |
| Enforce task timeouts & cancellation | **done** | `TASK_MAX_DURATION_SECONDS` (excluding human wait), `POST /api/v1/tasks/{id}/cancel`, `services/agent-worker/tests/test_reliability_worker.py`, `test_chaos_reliability.py` | Active in-flight HTTP call finishes or times out before next node boundary. |
| Persist workflow checkpoints & event history | **done** | LangGraph Postgres checkpointer + `agent_events` table, `services/agent-worker/worker/runner.py` | Checkpoint schema upgrades require care across incompatible graph changes. |
| Detect stuck runs | **done** | `TaskRun.heartbeat_at`, `agent_worker.sweep_stuck_runs` beat task, `RUN_STUCK` catalog entry, `test_reliability_worker.py` | Detection latency equals `STUCK_SWEEP_INTERVAL_SECONDS` + stage threshold. |
| Dead-letter handling for repeatedly failing jobs | **done** | `dead_letters` table, `DEAD_LETTERED`, `GET /api/v1/admin/dead-letters`, `test_reliability_api.py`, `test_reliability_worker.py` | Dead-lettered jobs require admin inspection and a new run. |
| Provider timeout & fallback behavior where tested | **done** | `LLM_REQUEST_TIMEOUT_SECONDS`, `LLM_FALLBACK_ENABLED`, `test_router.py`, `test_reliability_worker.py` | Fallback remains disabled until a fallback model passes the same eval bar. |
| Per-user & per-repository concurrency limits | **done** | `MAX_ACTIVE_TASKS_PER_USER`, `MAX_ACTIVE_TASKS_PER_REPOSITORY` with `pg_advisory_xact_lock`, `test_reliability_api.py` | Advisory lock assumes single Postgres primary. |
| Track model & prompt versions for each run | **done** | `llm_call` events + `evaluation/run_eval.py` metadata | Prompt version strings must be bumped manually on prompt edits. |
| Track token usage & latency by graph node and provider | **done** | `llm_call` `AgentEvent`s, `/api/v1/tasks/{id}/usage`, worker Prometheus metrics | Token counts rely on provider usage headers/payloads. |
| Enforce per-node & per-task token budgets | **done** | `TASK_TOKEN_BUDGET`, `NODE_TOKEN_BUDGET_*`, `USER_DAILY_TOKEN_LIMIT`, `test_router.py`, `test_reliability_api.py` | Multi-attempt runs can consume multiple budgets if retried manually. |
| Cache deterministic repo metadata & invalidate by commit SHA | **partial** | `repo_tools` + eval cache keyed by `(case_id, commit_sha, ...)`, `evaluation/tests/` | Full `cache_hit` Prometheus counter wiring in worker is minimal. |
| Preserve completed tool results when resuming after provider failure; no retries on permanent errors | **done** | `MemorySaver`/Postgres checkpointer + `PermanentProviderError` handling in `test_reliability_worker.py` | Requires idempotent or checkpointed node boundaries. |

## Security Checklist

| Item | Status | Evidence | Residual Risk |
|---|---|---|---|
| Verify GitHub webhook signatures | **done** | `POST /api/v1/webhooks/github` (`X-Hub-Signature-256` HMAC-SHA256 + `X-GitHub-Delivery` dedup), `test_github_webhooks.py` | Webhook secret rotation requires coordinated update. |
| Use least-privilege GitHub permissions | **done** | Read-only until Phase 7; separate `contents:write` & `pull_requests:write` in-memory tokens; `GITHUB_WRITE_ENABLED` kill switch | Installation owner must grant configured App permissions on GitHub. |
| Keep credentials out of prompts, logs, and sandbox environments | **done** | `redact_sensitive_fields`, `test_observability.py`, `test_logging.py`, zero secrets in sandbox env | Application code must continue using `structlog` + redaction processor. |
| Treat issue text, repo files, comments, and tool output as untrusted data | **done** | `<UNTRUSTED_*>` delimiters, plain-text UI rendering, `sanitize_untrusted_text`, `test_prompt_injection_regression.py` | Subtle semantic persuasion in text still requires human plan/final review. |
| Defend against prompt injection in repository content | **done** | Delimiters + strict Pydantic schemas + scope checks + `test_prompt_injection_regression.py` | Novel prompt-injection phrasing requires ongoing eval monitoring. |
| Restrict sandbox filesystem and network access | **done** | Non-root uid `10001`, read-only rootfs, `network_mode=none`, `cap_drop=ALL`, `runner.selftest` | Docker shares host kernel; microVM isolation needed for untrusted public repos. |
| Validate every path and command | **done** | `packages/repo-tools` canonicalization + `shared_schemas/command_policy.py` (`shell=False`), `test_command_policy.py` | New allowed commands must be added to the explicit allowlist. |
| Require approval for external write actions | **done** | `require_approved_plan` + `require_approved_final_review` guards, `test_approval_flow.py`, `test_publish_flow.py` | Approver must inspect diff & verification before clicking approve. |
| Record an audit trail for approvals and side effects | **done** | Append-only `audit_log` (`INSERT, SELECT` only for `agentic_app`), `test_security_auth_and_hardening.py` | Manual host/DB actions outside the API are not in `audit_log`. |
| Add secret scanning before pushing a branch | **done** | `inspect_diff` (`SECRET_DETECTED`) + `.github/workflows/security.yml` (`gitleaks`) | Regex/entropy patterns cannot catch arbitrary custom opaque secrets. |
| Provide task cancellation & workspace cleanup | **done** | `POST /api/v1/tasks/{id}/cancel`, `finally:` sandbox destroy & workspace cleanup, `test_chaos_reliability.py` | Host-level `SIGKILL` of `sandbox-manager` relies on startup orphan reaper. |
| Real authentication, sessions, CSRF & rate limiting | **done** | GitHub App PKCE login, `ALLOWED_GITHUB_LOGINS`, `__Host-session`, CSRF middleware, Redis rate limits, `test_security_auth_and_hardening.py` | Single-tenant invite allowlist only; enterprise SSO/RBAC is out of scope. |
