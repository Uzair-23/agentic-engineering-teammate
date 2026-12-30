# Demo Walkthrough (10–15 Minutes)

## Proposed Public Demo Repository

Make **`ledgercalc`** (from `evaluation/dataset/repos/ledgercalc/`) public as `<your-org>/ledgercalc`:
- **Why `ledgercalc`:** It is a tiny, self-contained Python 3.12 + `pytest` package (`pyproject.toml`, `src/ledgercalc/`, `tests/`) with zero external network or database dependencies, intuitive financial rounding/discount bugs, and fast `pytest` execution (< 1 second).
- **Suggested `README.md` for the demo repo:**
  - Short description of the library (`ledgercalc`: deterministic ledger line-item and rounding helpers).
  - Local test command: `pytest -v`.
  - Note that it is a controlled demo repository for the Agentic Software Engineering Teammate.

---

## Live Demo Script

### 1. Sign In & Repository Check (2 min)
1. Open `https://<your-staging-domain>/login` and click **Sign in with GitHub**.
2. Show that only users in `ALLOWED_GITHUB_LOGINS` receive a session (mention `/not-invited` for unauthorized logins).
3. Open **Repositories**, select `<your-org>/ledgercalc`, and open an existing issue (e.g., rounding bug in `ledgercalc`).

### 2. Start Task & Watch Investigation (3 min)
1. Click **Start Task** on the issue.
2. Point out:
   - `POST /api/v1/tasks` returns immediately (`201 Created`) and streams live updates over SSE.
   - The worker clones the repo at `base_sha` using a transient read-only `GIT_ASKPASS` token.
   - The investigation output separates **facts** (cited file paths/lines) from **hypotheses**.

### 3. Plan Approval Gate (2 min)
1. Show the task paused at `AWAITING_PLAN_APPROVAL`.
2. Point out:
   - **No code-editing step can run** until human approval is recorded in PostgreSQL.
   - Review `files_to_change` and `tests` in the structured plan, then click **Approve Plan**.

### 4. Isolated Sandbox Coding, Testing & Review (3–4 min)
1. Watch the timeline transition through `CODING` -> `TESTING` -> `REVIEWING`.
2. Point out:
   - The coding/test sandbox runs as non-root (`10001`), read-only rootfs, `network_mode=none`, zero secrets.
   - `run_allowed_command` only permits allowlisted commands (`pytest`, `ruff`, `python -m compileall`).
   - Deterministic diff inspection checks scope adherence and scans for secrets (`SECRET_DETECTED`).

### 5. Final Review & Draft PR (2–3 min)
1. At `AWAITING_HUMAN_REVIEW`, inspect the diff, test pass counts, and deterministic review report.
2. Click **Approve & Create Draft PR**.
3. Open the resulting **Draft PR** on GitHub and show that every test claim in the PR body comes deterministically from stored artifacts.

---

## What Can Go Wrong (And How to Handle It)

- **Rate-limit wait (`429` from Groq):** Point out the `rate_limit_wait` event in the timeline; `LLMRouter` backs off automatically using `retry-after` headers.
- **Missing third-party dependency:** If a test needs an uninstalled package while `SANDBOX_DEPENDENCY_INSTALL_ENABLED=false`, the task stops cleanly at `AWAITING_HUMAN_REVIEW` (`dependencies_not_installed`).
- **Accidental write concern:** Toggle `GITHUB_WRITE_ENABLED=false` (or run `scripts/ops/maintenance.sh on`) to halt new tasks or external GitHub writes immediately.
