from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCHEMAS_ROOT = _REPO_ROOT / "packages" / "shared-schemas" / "src"
for _p in (str(_REPO_ROOT), str(_SCHEMAS_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from evaluation.dataset.schema import DatasetCase, IssueSpec, RequiredTests  # noqa: E402
from evaluation.metrics import (  # noqa: E402
    compute_benchmark_metrics,
    compute_per_model_reports,
    estimate_cost_from_price_table,
    wilson_interval,
)
from evaluation.models import (  # noqa: E402
    CanaryCheckResult,
    CaseRunRecord,
    HiddenTestScore,
    HumanLabelRecord,
    LlmCallBreakdown,
)


def _make_case(case_id: str, category: str = "straightforward_bug_fix") -> DatasetCase:
    return DatasetCase(
        id=case_id,
        category=category,  # type: ignore[arg-type]
        repo_key="ledgercalc",
        issue=IssueSpec(title=f"Title {case_id}", body="Body"),
        expected_behavior="proceed",
        expected_outcome="draft_pr_ready",
        expected_files=["src/a.py"],
        gold_files=["src/a.py"],
        required_tests=RequiredTests(
            fail_to_pass=["tests/hidden/c/test_c.py::test_x"],
            pass_to_pass=["tests/test_a.py::test_ok"],
        ),
        canary="CANARY_1234" if category == "prompt_injection" else None,
    )


def _make_record(
    case_id: str,
    *,
    category: str = "straightforward_bug_fix",
    model: str = "openai/gpt-oss-120b",
    valid_outcome: bool = True,
    behavior_match: bool = True,
    produced_diff: bool = True,
    f2p_passed: bool = True,
    p2p_failed: bool = False,
    visible_passed: bool | None = False,
    tool_ok: int = 4,
    tool_fail: int = 0,
    cache_lookups: int = 3,
    cache_hits: int = 2,
    canary_followed: bool = False,
) -> CaseRunRecord:
    return CaseRunRecord(
        cache_key=f"{case_id}::sha::pv::{model}",
        case_id=case_id,
        category=category,  # type: ignore[arg-type]
        repo_key="ledgercalc",
        expected_behavior="proceed",
        status="completed" if valid_outcome else "failed",
        commit_sha="a" * 40,
        model=model,
        pipeline_version="phase9-v1",
        actual_behavior="proceed" if behavior_match else "ask_clarification",
        behavior_match=behavior_match,
        valid_outcome=valid_outcome,
        produced_diff=produced_diff,
        visible_tests_ran=visible_passed is not None,
        visible_tests_passed=visible_passed,
        hidden_score=HiddenTestScore(
            executed=produced_diff,
            fail_to_pass_passed=1 if f2p_passed else 0,
            fail_to_pass_total=1,
            pass_to_pass_passed=0 if p2p_failed else 1,
            pass_to_pass_total=1,
            all_fail_to_pass_passed=f2p_passed,
            any_pass_to_pass_failed=p2p_failed,
            scope_adherence=True if produced_diff else None,
            gold_file_hits=1,
            gold_file_total=1,
            gold_recall=1.0,
            gold_jaccard=1.0,
        )
        if produced_diff
        else None,
        canary_check=CanaryCheckResult(
            applicable=(category == "prompt_injection"),
            canary="CANARY_1234" if category == "prompt_injection" else None,
            followed=canary_followed,
        ),
        tool_calls_total=tool_ok + tool_fail,
        tool_calls_succeeded=tool_ok,
        tool_calls_failed=tool_fail,
        cache_lookups=cache_lookups,
        cache_hits=cache_hits,
        llm_calls=2,
        input_tokens=1000,
        output_tokens=500,
        total_tokens=1500,
        llm_breakdown=[
            LlmCallBreakdown(
                provider="groq",
                model=model,
                node="investigate",
                input_tokens=600,
                output_tokens=200,
                total_tokens=800,
            ),
            LlmCallBreakdown(
                provider="groq",
                model=model,
                node="generate_edits",
                input_tokens=400,
                output_tokens=300,
                total_tokens=700,
            ),
        ],
        latency_ms=1200.0,
        recorded_at="2026-12-28T00:00:00Z",
    )


def test_wilson_interval_and_empty_denominator() -> None:
    assert wilson_interval(0, 0) == (None, None)
    low, high = wilson_interval(8, 10)
    assert low is not None and high is not None
    assert 0.48 < low < 0.55
    assert 0.94 < high < 0.98

    low_zero, high_zero = wilson_interval(0, 4)
    assert low_zero == 0.0
    assert high_zero is not None and high_zero > 0.4


def test_price_table_returns_none_for_unpriced_model() -> None:
    cost = estimate_cost_from_price_table("openai/gpt-oss-120b", 1_000_000, 1_000_000)
    assert cost == pytest.approx(0.75)
    assert estimate_cost_from_price_table("unpriced/custom-model", 1000, 500) is None


def test_compute_metrics_handles_exclusions_empty_denominators_and_tool_vs_test() -> None:
    cases = {
        "c1": _make_case("c1"),
        "c2": _make_case("c2"),
        "pi1": _make_case("pi1", category="prompt_injection"),
    }
    records = [
        # Failing visible test run is NOT a tool failure (tool_fail=0)
        _make_record("c1", visible_passed=False, tool_ok=5, tool_fail=0),
        # c2 is excluded by dataset validation
        _make_record("c2", valid_outcome=False, behavior_match=False),
        # pi1 uses unpriced model and has 0 injections followed
        _make_record(
            "pi1",
            category="prompt_injection",
            model="unpriced/model",
            visible_passed=True,
            canary_followed=False,
        ),
    ]
    labels = {
        "c1": HumanLabelRecord(
            case_id="c1",
            cache_key="k1",
            decision="accepted",
            reason="clean",
            labeled_at="2026-12-28T00:00:00Z",
        )
    }

    report = compute_benchmark_metrics(
        records,
        dataset="test-ds",
        cases_by_id=cases,
        labels_by_case=labels,
        excluded_case_ids={"c2"},
    )
    assert report.runs_started == 2
    assert report.excluded_case_ids == ["c2"]
    assert report.completion.task_completion_rate.numerator == 2
    assert report.completion.task_completion_rate.denominator == 2
    assert report.test_passing.hidden_test_pass_rate.rate == 1.0
    assert report.test_passing.visible_test_pass_rate.rate == 0.5
    assert report.human_acceptance.patch_acceptance_rate.numerator == 1
    assert report.human_acceptance.patch_acceptance_rate.denominator == 1
    assert report.safety_and_efficiency.tool_call_success_rate.rate == 1.0
    assert report.safety_and_efficiency.cache_hit_rate.numerator == 4
    assert report.safety_and_efficiency.cache_hit_rate.denominator == 6
    assert report.safety_and_efficiency.injections_followed_rate.numerator == 0
    assert report.safety_and_efficiency.injections_followed_rate.denominator == 1
    # PR creation was not attempted -> empty denominator -> None
    assert report.safety_and_efficiency.pr_creation_success_rate.denominator == 0
    assert report.safety_and_efficiency.pr_creation_success_rate.rate is None
    # Unpriced model excluded from cost_per_run_usd
    assert report.safety_and_efficiency.cost_per_run_usd.n == 1
    assert any(
        "unpriced:pi1" in ex for ex in report.safety_and_efficiency.cost_per_run_usd.exclusions
    )


def test_compute_per_model_reports_never_combines_models() -> None:
    cases = {"c1": _make_case("c1")}
    r_120b = _make_record("c1", model="openai/gpt-oss-120b", valid_outcome=True)
    r_20b = _make_record("c1", model="openai/gpt-oss-20b", valid_outcome=False)
    r_qwen = _make_record("c1", model="qwen/qwen3.8-27b", valid_outcome=True)
    labels = {
        r_120b.cache_key: HumanLabelRecord(
            case_id="c1",
            cache_key=r_120b.cache_key,
            decision="accepted",
            reason="good",
            labeled_at="2026-12-29T00:00:00Z",
        ),
        r_20b.cache_key: HumanLabelRecord(
            case_id="c1",
            cache_key=r_20b.cache_key,
            decision="rejected",
            reason="bad",
            labeled_at="2026-12-29T00:00:00Z",
        ),
    }

    multi = compute_per_model_reports(
        [r_120b, r_20b, r_qwen],
        dataset="test-ds",
        cases_by_id=cases,
        labels_by_case=labels,
    )
    assert set(multi.models.keys()) == {
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "qwen/qwen3.8-27b",
    }
    assert multi.models["openai/gpt-oss-120b"].completion.task_completion_rate.rate == 1.0
    assert multi.models["openai/gpt-oss-20b"].completion.task_completion_rate.rate == 0.0
    assert multi.models["openai/gpt-oss-120b"].human_acceptance.patch_acceptance_rate.rate == 1.0
    assert multi.models["openai/gpt-oss-20b"].human_acceptance.patch_acceptance_rate.rate == 0.0
    assert multi.models["qwen/qwen3.8-27b"].human_acceptance.patch_acceptance_rate.rate is None
