"""Deterministic unit tests for the Phase 0 baseline script using mocked SDK responses."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from scripts.phase0_baseline import run_baseline as baseline
else:
    _spec = importlib.util.spec_from_file_location(
        "run_baseline", Path(__file__).resolve().parent / "run_baseline.py"
    )
    assert _spec is not None and _spec.loader is not None
    baseline = importlib.util.module_from_spec(_spec)
    sys.modules["run_baseline"] = baseline
    _spec.loader.exec_module(baseline)


def _valid_payload_for(task_type: str) -> str:
    if task_type == "issue_understanding":
        return json.dumps(
            {
                "issue_summary": "parse_port raises ValueError on empty string",
                "expected_behavior": "Raise InvalidConfigError",
                "observed_behavior": "Raises ValueError",
                "relevant_files": [{"path": "app/config.py", "reason": "Port parser"}],
                "hypotheses": [
                    {
                        "description": "int() call is unguarded",
                        "evidence": ["app/config.py"],
                        "confidence": 0.9,
                    }
                ],
                "missing_information": [],
                "recommended_next_step": "Wrap int() in try/except",
            }
        )
    if task_type == "implementation_plan":
        return json.dumps(
            {
                "objective": "Handle invalid profile input safely",
                "steps": [
                    {
                        "description": "Catch ValidationError",
                        "files": ["app/routes/profile.py"],
                        "type": "modify",
                    }
                ],
                "test_commands": ["pytest tests/test_profile.py"],
                "risks": ["Error status code changes from 500 to 422"],
            }
        )
    return json.dumps(
        {
            "summary": "Fix matches approved plan and passes tests",
            "matches_approved_plan": True,
            "unrelated_modifications": [],
            "security_or_correctness_risks": [],
            "tests_cover_behavior": True,
            "missing_evidence": [],
            "approved": True,
        }
    )


def _make_config(provider: str = "gemini", rpm: int = 5, rpd: int = 20, tpm: int = 250_000) -> baseline.ProviderConfig:
    return baseline.ProviderConfig(
        provider=provider,
        api_key=f"secret-{provider}",
        model_id=f"{provider}-test-model",
        timeout_seconds=30.0,
        rpm=rpm,
        rpd=rpd,
        tpm=tpm,
        tpd=200_000 if provider == "groq" else None,
    )


def test_fixtures_file_has_expected_six_tasks_under_3000_tokens() -> None:
    fixtures = json.loads(baseline.DEFAULT_FIXTURES_PATH.read_text(encoding="utf-8"))
    assert len(fixtures) == 6
    counts = {"issue_understanding": 0, "implementation_plan": 0, "diff_review": 0}
    for item in fixtures:
        counts[item["task_type"]] += 1
        est_tokens = baseline.estimate_tokens(baseline.SYSTEM_PROMPT + baseline.build_prompt(item))
        assert est_tokens < baseline.GROQ_MAX_ESTIMATED_INPUT_TOKENS
    assert counts == {
        "issue_understanding": 2,
        "implementation_plan": 2,
        "diff_review": 2,
    }


def test_load_provider_configs_reads_limits_and_ignores_placeholders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(baseline, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("GEMINI_API_KEY", "<your-gemini-api-key>")
    monkeypatch.setenv("LLM_PRIMARY_MODEL", "<configured-gemini-flash-model-id>")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_secret_123")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setenv("LLM_FALLBACK_RPM", "30")
    monkeypatch.setenv("LLM_FALLBACK_RPD", "1000")
    monkeypatch.setenv("LLM_FALLBACK_TPM", "8000")
    monkeypatch.setenv("LLM_FALLBACK_TPD", "200000")

    configs = baseline.load_provider_configs()
    assert len(configs) == 1
    assert configs[0].provider == "groq"
    assert configs[0].model_id == "openai/gpt-oss-120b"
    assert configs[0].rpm == 30
    assert configs[0].rpd == 1000
    assert configs[0].tpm == 8000
    assert configs[0].tpd == 200_000


def test_call_groq_uses_raw_response_headers_and_max_completion_tokens() -> None:
    cfg = _make_config("groq", rpm=30, rpd=1000, tpm=8000)
    captured_kwargs: dict[str, object] = {}
    parsed_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
        usage=SimpleNamespace(prompt_tokens=120, completion_tokens=45),
    )
    raw_response = SimpleNamespace(
        headers={
            "x-ratelimit-remaining-tokens": "6500",
            "x-ratelimit-reset-tokens": "12s",
            "x-ratelimit-remaining-requests": "29",
        },
        parse=lambda: parsed_response,
    )

    def create_raw(**kwargs: object) -> SimpleNamespace:
        captured_kwargs.update(kwargs)
        return raw_response

    mock_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(with_raw_response=SimpleNamespace(create=create_raw))
        )
    )

    resp = baseline.call_groq(cfg, "prompt", client_factory=lambda _cfg: mock_client)
    assert captured_kwargs["max_completion_tokens"] == 2000
    assert resp.text == '{"ok": true}'
    assert resp.input_tokens == 120
    assert resp.output_tokens == 45
    assert resp.rate_limit_headers["x-ratelimit-remaining-tokens"] == "6500"
    assert resp.api_used == "chat.completions"


def test_call_gemini_records_generate_content_api_and_usage() -> None:
    cfg = _make_config("gemini")
    mock_response = SimpleNamespace(
        text='{"ok": true}',
        usage_metadata=SimpleNamespace(prompt_token_count=90, candidates_token_count=30),
    )

    resp = baseline.call_gemini(
        cfg, "prompt", client_factory=lambda _c, _s, _p: mock_response
    )
    assert resp.text == '{"ok": true}'
    assert resp.input_tokens == 90
    assert resp.output_tokens == 30
    assert resp.api_used == "generateContent"


def test_gemini_sleeps_at_least_15s_between_calls() -> None:
    cfg = _make_config("gemini", rpm=5, rpd=20)
    sleeps: list[float] = []
    now = {"t": 100.0}
    tracker = baseline.RateLimitTracker(
        cfg, sleep_fn=sleeps.append, clock_fn=lambda: now["t"]
    )
    tracker.record_attempt()
    now["t"] = 102.0  # only 2s elapsed
    tracker.wait_before_call(est_input_tokens=500)
    assert sleeps == [13.0]


def test_groq_waits_for_tpm_reset_when_remaining_tokens_low() -> None:
    cfg = _make_config("groq", rpm=30, rpd=1000, tpm=8000)
    sleeps: list[float] = []
    now = {"t": 100.0}
    tracker = baseline.RateLimitTracker(
        cfg, sleep_fn=sleeps.append, clock_fn=lambda: now["t"]
    )
    tracker.record_attempt(
        headers={
            "x-ratelimit-remaining-tokens": "1500",
            "x-ratelimit-reset-tokens": "42s",
        },
        tokens=6500,
    )
    now["t"] = 101.0
    tracker.wait_before_call(est_input_tokens=900)
    assert sleeps == [43.0]


def test_gemini_429_retries_once_honoring_retry_after_and_aborts_on_rpd() -> None:
    class RateLimitError(Exception):
        status_code = 429

        def __init__(self, msg: str, headers: dict[str, str]) -> None:
            super().__init__(msg)
            self.response = SimpleNamespace(headers=headers)

    cfg = _make_config("gemini", rpm=5, rpd=20)
    sleeps: list[float] = []
    tracker = baseline.RateLimitTracker(cfg, sleep_fn=sleeps.append, clock_fn=lambda: 100.0)
    task = {"task_id": "issue_1", "task_type": "issue_understanding", "input": {"title": "t"}}
    calls = {"count": 0}

    def caller_succeeds_after_retry(_cfg: baseline.ProviderConfig, _prompt: str) -> baseline.ProviderCallResponse:
        calls["count"] += 1
        if calls["count"] == 1:
            raise RateLimitError("429 too many requests", {"Retry-After": "22"})
        return baseline.ProviderCallResponse(
            text=_valid_payload_for("issue_understanding"),
            input_tokens=100,
            output_tokens=60,
            api_used="generateContent",
            sdk_used="google-genai",
            rate_limit_headers={},
        )

    result, should_abort = baseline.run_single_task(
        task,
        cfg,
        secrets_to_redact=["secret-gemini"],
        tracker=tracker,
        caller_override=caller_succeeds_after_retry,
    )
    assert result.validated is True
    assert result.retry_count == 1
    assert result.api_used == "generateContent"
    assert should_abort is False
    assert 22.0 in sleeps

    # Daily quota exhaustion aborts immediately without retrying
    tracker2 = baseline.RateLimitTracker(cfg, sleep_fn=sleeps.append, clock_fn=lambda: 200.0)

    def caller_rpd(_cfg: baseline.ProviderConfig, _prompt: str) -> baseline.ProviderCallResponse:
        raise RateLimitError("Quota exceeded for RequestsPerDay (RPD)", {})

    rpd_result, rpd_abort = baseline.run_single_task(
        task,
        cfg,
        secrets_to_redact=["secret-gemini"],
        tracker=tracker2,
        caller_override=caller_rpd,
    )
    assert rpd_result.validated is False
    assert rpd_result.retry_count == 0
    assert rpd_abort is True


def test_dry_run_and_limit_do_not_call_apis_or_write_output(tmp_path: Path) -> None:
    output_file = tmp_path / "eval-results" / "phase0_baseline.json"
    providers = [_make_config("gemini"), _make_config("groq", rpm=30, rpd=1000, tpm=8000)]

    summary = baseline.run_baseline(
        fixtures_path=baseline.DEFAULT_FIXTURES_PATH,
        output_path=output_file,
        providers=providers,
        limit=2,
        dry_run=True,
    )
    assert summary["dry_run"] is True
    assert summary["fixture_count"] == 2
    assert len(summary["planned_calls"]) == 4
    assert not output_file.exists()


def test_run_baseline_writes_results_with_limit_and_api_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output_file = tmp_path / "eval-results" / "phase0_baseline.json"
    providers = [_make_config("gemini"), _make_config("groq", rpm=30, rpd=1000, tpm=8000)]

    def fake_caller(cfg: baseline.ProviderConfig, prompt: str) -> baseline.ProviderCallResponse:
        for ttype in baseline.TASK_SCHEMAS:
            if f"Task type: {ttype}" in prompt:
                return baseline.ProviderCallResponse(
                    text=_valid_payload_for(ttype),
                    input_tokens=100,
                    output_tokens=50,
                    api_used="generateContent" if cfg.provider == "gemini" else "chat.completions",
                    sdk_used="google-genai" if cfg.provider == "gemini" else "groq",
                    rate_limit_headers=(
                        {"x-ratelimit-remaining-tokens": "7800"}
                        if cfg.provider == "groq"
                        else {}
                    ),
                )
        raise AssertionError("Unknown task type in prompt")

    monkeypatch.setitem(baseline.PROVIDER_CALLERS, "gemini", fake_caller)
    monkeypatch.setitem(baseline.PROVIDER_CALLERS, "groq", fake_caller)

    payload = baseline.run_baseline(
        fixtures_path=baseline.DEFAULT_FIXTURES_PATH,
        output_path=output_file,
        providers=providers,
        limit=2,
        sleep_fn=lambda _s: None,
    )

    assert output_file.exists()
    written = json.loads(output_file.read_text(encoding="utf-8"))
    assert written["fixture_count"] == 2
    assert len(written["results"]) == 4
    gemini_rows = [r for r in written["results"] if r["provider"] == "gemini"]
    assert all(r["api_used"] == "generateContent" for r in gemini_rows)
    assert "secret-gemini" not in output_file.read_text(encoding="utf-8")
    assert "secret-groq" not in output_file.read_text(encoding="utf-8")
    assert payload == written
