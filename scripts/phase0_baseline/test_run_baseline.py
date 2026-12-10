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


def test_fixtures_file_has_expected_six_tasks() -> None:
    fixtures = json.loads(baseline.DEFAULT_FIXTURES_PATH.read_text(encoding="utf-8"))
    assert len(fixtures) == 6
    counts = {"issue_understanding": 0, "implementation_plan": 0, "diff_review": 0}
    for item in fixtures:
        counts[item["task_type"]] += 1
    assert counts == {
        "issue_understanding": 2,
        "implementation_plan": 2,
        "diff_review": 2,
    }


def test_load_provider_configs_ignores_placeholders(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(baseline, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("GEMINI_API_KEY", "<your-gemini-api-key>")
    monkeypatch.setenv("LLM_PRIMARY_MODEL", "<configured-gemini-flash-model-id>")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_secret_123")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "llama-test-model")

    configs = baseline.load_provider_configs()
    assert len(configs) == 1
    assert configs[0].provider == "groq"
    assert configs[0].model_id == "llama-test-model"


def test_call_groq_extracts_usage_with_mock_client() -> None:
    cfg = baseline.ProviderConfig("groq", "gsk_secret", "groq-test", 30.0)
    mock_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
        usage=SimpleNamespace(prompt_tokens=120, completion_tokens=45),
    )
    mock_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **_kwargs: mock_response))
    )

    text, in_tok, out_tok = baseline.call_groq(
        cfg, "prompt", client_factory=lambda _cfg: mock_client
    )
    assert text == '{"ok": true}'
    assert in_tok == 120
    assert out_tok == 45


def test_call_gemini_extracts_usage_with_mock_client() -> None:
    cfg = baseline.ProviderConfig("gemini", "AIza_secret", "gemini-test", 30.0)
    mock_response = SimpleNamespace(
        text='{"ok": true}',
        usage_metadata=SimpleNamespace(prompt_token_count=90, candidates_token_count=30),
    )

    text, in_tok, out_tok = baseline.call_gemini(
        cfg, "prompt", client_factory=lambda _c, _s, _p: mock_response
    )
    assert text == '{"ok": true}'
    assert in_tok == 90
    assert out_tok == 30


def test_run_single_task_retries_validation_error_and_records_tokens() -> None:
    cfg = baseline.ProviderConfig("gemini", "secret-xyz", "gemini-flash-test", 30.0)
    task = {"task_id": "issue_1", "task_type": "issue_understanding", "input": {"title": "t"}}
    calls = {"count": 0}

    def fake_caller(_cfg: baseline.ProviderConfig, _prompt: str) -> tuple[str, int, int]:
        calls["count"] += 1
        if calls["count"] == 1:
            return "```json\n{\"bad\": true}\n```", 50, 10
        return _valid_payload_for("issue_understanding"), 55, 40

    result = baseline.run_single_task(
        task,
        cfg,
        secrets_to_redact=["secret-xyz"],
        caller_override=fake_caller,
        sleep_fn=lambda _s: None,
    )
    assert result.validated is True
    assert result.retry_count == 1
    assert result.input_tokens == 105
    assert result.output_tokens == 50
    assert result.error is None


def test_run_single_task_does_not_retry_permanent_error_and_redacts_key() -> None:
    class AuthenticationError(Exception):
        status_code = 401

    cfg = baseline.ProviderConfig("groq", "super-secret-key", "groq-test", 30.0)
    task = {"task_id": "plan_1", "task_type": "implementation_plan", "input": {"x": 1}}

    def failing_caller(_cfg: baseline.ProviderConfig, _prompt: str) -> tuple[str, int, int]:
        raise AuthenticationError("Invalid key super-secret-key")

    result = baseline.run_single_task(
        task,
        cfg,
        secrets_to_redact=["super-secret-key"],
        caller_override=failing_caller,
        sleep_fn=lambda _s: None,
    )
    assert result.validated is False
    assert result.retry_count == 0
    assert result.error is not None
    assert "super-secret-key" not in result.error
    assert "[REDACTED]" in result.error


def test_run_baseline_writes_results_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    output_file = tmp_path / "eval-results" / "phase0_baseline.json"
    providers = [
        baseline.ProviderConfig("gemini", "k1", "gemini-m", 30.0),
        baseline.ProviderConfig("groq", "k2", "groq-m", 30.0),
    ]

    def fake_caller(cfg: baseline.ProviderConfig, prompt: str) -> tuple[str, int, int]:
        for ttype in baseline.TASK_SCHEMAS:
            if f"Task type: {ttype}" in prompt:
                return _valid_payload_for(ttype), 100, 50
        raise AssertionError("Unknown task type in prompt")

    monkeypatch.setitem(baseline.PROVIDER_CALLERS, "gemini", fake_caller)
    monkeypatch.setitem(baseline.PROVIDER_CALLERS, "groq", fake_caller)

    payload = baseline.run_baseline(
        fixtures_path=baseline.DEFAULT_FIXTURES_PATH,
        output_path=output_file,
        providers=providers,
    )

    assert output_file.exists()
    written = json.loads(output_file.read_text(encoding="utf-8"))
    assert written["fixture_count"] == 6
    assert written["providers_tested"] == ["gemini", "groq"]
    assert len(written["results"]) == 12
    assert all(r["validated"] is True for r in written["results"])
    assert "k1" not in output_file.read_text(encoding="utf-8")
    assert "k2" not in output_file.read_text(encoding="utf-8")
    assert payload == written
