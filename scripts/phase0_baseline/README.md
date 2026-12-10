# Phase 0 Baseline Evaluation (Throwaway)

> **Throwaway script:** This folder exists solely to capture Phase 0 baseline latency, token usage, and structured-output validation metrics against Gemini and Groq directly before the shared `LLM Router` is built. **Delete this folder in Phase 1.**

## Environment Variables

Configure values in `.env` (never commit real keys):

- `GEMINI_API_KEY` — Gemini API key (optional; skipped if unset or placeholder)
- `LLM_PRIMARY_MODEL` — Gemini Flash model ID (required when `GEMINI_API_KEY` is set)
- `GROQ_API_KEY` — Groq API key (optional; skipped if unset or placeholder)
- `LLM_FALLBACK_MODEL` — Groq candidate model ID (required when `GROQ_API_KEY` is set)
- `LLM_REQUEST_TIMEOUT_SECONDS` — Request timeout in seconds (default: `60`)

## Usage

Run the baseline script against the 6 fixture tasks:

```bash
python scripts/phase0_baseline/run_baseline.py
```

Results are written to `eval-results/phase0_baseline.json`.

Run the mocked unit tests:

```bash
pytest scripts/phase0_baseline/test_run_baseline.py
```
