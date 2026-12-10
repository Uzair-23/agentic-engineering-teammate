# Phase 0 Baseline Evaluation (Throwaway)

> **Throwaway script:** This folder exists solely to capture Phase 0 baseline latency, token usage, rate-limit headers, and structured-output validation metrics against Gemini and Groq directly before the shared `LLM Router` is built. **Delete this folder in Phase 1.**

## Environment Variables

Configure values in `.env` (never commit real keys):

- `GEMINI_API_KEY` — Gemini API key (optional; skipped if unset or placeholder)
- `LLM_PRIMARY_MODEL` — Gemini model ID (required when `GEMINI_API_KEY` is set)
- `LLM_PRIMARY_RPM` / `LLM_PRIMARY_RPD` / `LLM_PRIMARY_TPM` — Free-tier limits (defaults: `5` / `20` / `250000`)
- `GROQ_API_KEY` — Groq API key (optional; skipped if unset or placeholder)
- `LLM_FALLBACK_MODEL` — Groq candidate model ID (required when `GROQ_API_KEY` is set)
- `LLM_FALLBACK_RPM` / `LLM_FALLBACK_RPD` / `LLM_FALLBACK_TPM` / `LLM_FALLBACK_TPD` — Free-tier limits (defaults: `30` / `1000` / `8000` / `200000`)
- `LLM_REQUEST_TIMEOUT_SECONDS` — Request timeout in seconds (default: `60`)

## Usage

Preview the run plan without spending quota:

```bash
python scripts/phase0_baseline/run_baseline.py --dry-run
```

Run a bounded subset (e.g., first 2 fixtures) or all 6 fixtures:

```bash
python scripts/phase0_baseline/run_baseline.py --limit 2
python scripts/phase0_baseline/run_baseline.py
```

Results are written to `eval-results/phase0_baseline.json`.

Run the mocked unit tests:

```bash
pytest scripts/phase0_baseline/test_run_baseline.py
```
