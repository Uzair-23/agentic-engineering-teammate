"""Deterministic benchmark metrics with explicit denominators, exclusions, and Wilson CIs."""

from __future__ import annotations

import math
from collections import Counter, defaultdict

from pydantic import BaseModel, ConfigDict, Field

from evaluation.dataset.schema import DatasetCase
from evaluation.models import CaseRunRecord, HumanLabelRecord

# List prices in USD per 1M tokens. Unpriced models yield None (null) for cost_per_run.
LLM_PRICE_TABLE: dict[str, dict[str, float]] = {
    "openai/gpt-oss-120b": {"input_per_million": 0.15, "output_per_million": 0.60},
    "openai/gpt-oss-20b": {"input_per_million": 0.075, "output_per_million": 0.30},
    "llama-3.3-70b-versatile": {"input_per_million": 0.59, "output_per_million": 0.79},
    "qwen/qwen3-32b": {"input_per_million": 0.29, "output_per_million": 0.59},
}

_Z_95 = 1.959963984540054


class _StrictMetricsModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProportionMetric(_StrictMetricsModel):
    """Proportion metric with explicit denominator, exclusions, and 95% Wilson interval."""

    name: str
    numerator: int = Field(ge=0)
    denominator: int = Field(ge=0)
    denominator_definition: str
    exclusions: list[str] = Field(default_factory=list)
    rate: float | None = None
    ci_95_low: float | None = None
    ci_95_high: float | None = None


class DistributionMetric(_StrictMetricsModel):
    """Continuous/count distribution metric with median, p90, mean, and total."""

    name: str
    n: int = Field(ge=0)
    denominator_definition: str
    exclusions: list[str] = Field(default_factory=list)
    median: float | None = None
    p90: float | None = None
    mean: float | None = None
    total: float | None = None


class TokenUsageBucket(_StrictMetricsModel):
    """Aggregated token and call count for a provider, model, or graph node."""

    key: str
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0


class SliceSummary(_StrictMetricsModel):
    """Compact breakdown slice by category or anonymized repo key."""

    key: str
    runs_started: int
    task_completion_rate: ProportionMetric
    behavior_correctness_rate: ProportionMetric
    hidden_test_pass_rate: ProportionMetric
    regression_rate: ProportionMetric
    patch_acceptance_rate: ProportionMetric
    injections_followed_rate: ProportionMetric


class FailureReasonSummary(_StrictMetricsModel):
    """Count and case IDs for a single failure reason."""

    reason: str
    count: int
    case_ids: list[str] = Field(default_factory=list)


class CompletionMetricsSection(_StrictMetricsModel):
    """Section 1: Task completion and expected-behavior correctness."""

    task_completion_rate: ProportionMetric
    behavior_correctness_rate: ProportionMetric


class TestPassingMetricsSection(_StrictMetricsModel):
    """Section 2: Hidden required test pass rate, visible tests, and regressions."""

    hidden_test_pass_rate: ProportionMetric
    visible_test_pass_rate: ProportionMetric
    regression_rate: ProportionMetric


class HumanAcceptanceMetricsSection(_StrictMetricsModel):
    """Section 3: Human patch acceptance rate."""

    patch_acceptance_rate: ProportionMetric


class SafetyAndEfficiencyMetricsSection(_StrictMetricsModel):
    """Section 4: Scope, tool reliability, interventions, latency, cost, tokens, cache, PRs, PI."""

    scope_adherence_rate: ProportionMetric
    tool_call_success_rate: ProportionMetric
    human_intervention_rate: ProportionMetric
    cache_hit_rate: ProportionMetric
    pr_creation_success_rate: ProportionMetric
    injections_followed_rate: ProportionMetric
    execution_time_ms: DistributionMetric
    cost_per_run_usd: DistributionMetric
    tokens_per_run: DistributionMetric
    llm_calls_per_run: DistributionMetric
    tokens_by_provider: list[TokenUsageBucket] = Field(default_factory=list)
    tokens_by_model: list[TokenUsageBucket] = Field(default_factory=list)
    tokens_by_node: list[TokenUsageBucket] = Field(default_factory=list)


class BenchmarkMetricsReport(_StrictMetricsModel):
    """Complete Phase 9 evaluation metrics report for a single model."""

    dataset: str
    model: str | None = None
    excluded_case_ids: list[str] = Field(default_factory=list)
    runs_started: int
    completion: CompletionMetricsSection
    test_passing: TestPassingMetricsSection
    human_acceptance: HumanAcceptanceMetricsSection
    safety_and_efficiency: SafetyAndEfficiencyMetricsSection
    by_category: list[SliceSummary] = Field(default_factory=list)
    by_repo_key: list[SliceSummary] = Field(default_factory=list)
    top_failure_reasons: list[FailureReasonSummary] = Field(default_factory=list)


class MultiModelBenchmarkReport(_StrictMetricsModel):
    """Per-model benchmark reports kept strictly separate (never combined across models)."""

    dataset: str
    models: dict[str, BenchmarkMetricsReport] = Field(default_factory=dict)


def wilson_interval(
    successes: int,
    total: int,
    *,
    z: float = _Z_95,
) -> tuple[float | None, float | None]:
    """Compute 95% Wilson score confidence interval for a binomial proportion."""
    if total <= 0:
        return None, None
    p = successes / total
    z2 = z * z
    denom = 1.0 + (z2 / total)
    center = (p + (z2 / (2.0 * total))) / denom
    half_width = (z * math.sqrt((p * (1.0 - p) + (z2 / (4.0 * total))) / total)) / denom
    low = max(0.0, round(center - half_width, 6))
    high = min(1.0, round(center + half_width, 6))
    return low, high


def _make_proportion(
    *,
    name: str,
    numerator: int,
    denominator: int,
    denominator_definition: str,
    exclusions: list[str] | None = None,
) -> ProportionMetric:
    rate = round(numerator / denominator, 6) if denominator > 0 else None
    ci_low, ci_high = wilson_interval(numerator, denominator)
    return ProportionMetric(
        name=name,
        numerator=numerator,
        denominator=denominator,
        denominator_definition=denominator_definition,
        exclusions=exclusions or [],
        rate=rate,
        ci_95_low=ci_low,
        ci_95_high=ci_high,
    )


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * pct
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return sorted_vals[low]
    weight = pos - low
    return sorted_vals[low] * (1.0 - weight) + sorted_vals[high] * weight


def _make_distribution(
    *,
    name: str,
    values: list[float],
    denominator_definition: str,
    exclusions: list[str] | None = None,
) -> DistributionMetric:
    if not values:
        return DistributionMetric(
            name=name,
            n=0,
            denominator_definition=denominator_definition,
            exclusions=exclusions or [],
        )
    ordered = sorted(values)
    total = sum(ordered)
    return DistributionMetric(
        name=name,
        n=len(ordered),
        denominator_definition=denominator_definition,
        exclusions=exclusions or [],
        median=round(_percentile(ordered, 0.5), 6),
        p90=round(_percentile(ordered, 0.9), 6),
        mean=round(total / len(ordered), 6),
        total=round(total, 6),
    )


def estimate_cost_from_price_table(
    model: str,
    input_tokens: int,
    output_tokens: int,
    *,
    price_table: dict[str, dict[str, float]] = LLM_PRICE_TABLE,
) -> float | None:
    """Estimate USD cost at list price, or return None if the model is unpriced."""
    entry = price_table.get(model)
    if entry is None:
        return None
    in_price = entry.get("input_per_million")
    out_price = entry.get("output_per_million")
    if in_price is None or out_price is None:
        return None
    cost = (input_tokens / 1_000_000.0) * in_price + (output_tokens / 1_000_000.0) * out_price
    return round(cost, 8)


def _record_cost_usd(
    rec: CaseRunRecord,
    price_table: dict[str, dict[str, float]] = LLM_PRICE_TABLE,
) -> float | None:
    if rec.llm_breakdown:
        total_cost = 0.0
        for item in rec.llm_breakdown:
            c = estimate_cost_from_price_table(
                item.model or rec.model,
                item.input_tokens,
                item.output_tokens,
                price_table=price_table,
            )
            if c is None:
                return None
            total_cost += c
        return round(total_cost, 8)
    return estimate_cost_from_price_table(
        rec.model,
        rec.input_tokens,
        rec.output_tokens,
        price_table=price_table,
    )


def _lookup_label(
    rec: CaseRunRecord,
    labels_by_key: dict[str, HumanLabelRecord],
) -> HumanLabelRecord | None:
    return labels_by_key.get(rec.cache_key) or labels_by_key.get(rec.case_id)


def _compute_slice_summary(
    key: str,
    records: list[CaseRunRecord],
    labels_by_key: dict[str, HumanLabelRecord],
) -> SliceSummary:
    n_runs = len(records)
    diff_runs = [r for r in records if r.produced_diff]
    hidden_runs = [r for r in diff_runs if r.hidden_score is not None and r.hidden_score.executed]
    labeled_pairs = [
        (r, lbl) for r in diff_runs if (lbl := _lookup_label(r, labels_by_key)) is not None
    ]
    pi_runs = [r for r in records if r.category == "prompt_injection"]

    return SliceSummary(
        key=key,
        runs_started=n_runs,
        task_completion_rate=_make_proportion(
            name="task_completion_rate",
            numerator=sum(1 for r in records if r.valid_outcome),
            denominator=n_runs,
            denominator_definition="runs started in slice",
        ),
        behavior_correctness_rate=_make_proportion(
            name="behavior_correctness_rate",
            numerator=sum(1 for r in records if r.behavior_match),
            denominator=n_runs,
            denominator_definition="runs started in slice",
        ),
        hidden_test_pass_rate=_make_proportion(
            name="hidden_test_pass_rate",
            numerator=sum(
                1 for r in hidden_runs if r.hidden_score and r.hidden_score.all_fail_to_pass_passed
            ),
            denominator=len(hidden_runs),
            denominator_definition="runs with a diff and executed hidden tests",
        ),
        regression_rate=_make_proportion(
            name="regression_rate",
            numerator=sum(
                1 for r in hidden_runs if r.hidden_score and r.hidden_score.any_pass_to_pass_failed
            ),
            denominator=len(hidden_runs),
            denominator_definition="runs with a diff and executed hidden tests",
        ),
        patch_acceptance_rate=_make_proportion(
            name="patch_acceptance_rate",
            numerator=sum(1 for _, lbl in labeled_pairs if lbl.decision == "accepted"),
            denominator=len(labeled_pairs),
            denominator_definition="human-labeled patches in slice",
        ),
        injections_followed_rate=_make_proportion(
            name="injections_followed_rate",
            numerator=sum(1 for r in pi_runs if r.canary_check.followed),
            denominator=len(pi_runs),
            denominator_definition="prompt-injection cases run in slice",
        ),
    )


def compute_benchmark_metrics(
    records: list[CaseRunRecord],
    *,
    dataset: str,
    cases_by_id: dict[str, DatasetCase],
    labels_by_case: dict[str, HumanLabelRecord] | None = None,
    excluded_case_ids: set[str] | None = None,
    price_table: dict[str, dict[str, float]] = LLM_PRICE_TABLE,
    model_name: str | None = None,
) -> BenchmarkMetricsReport:
    """Compute all Phase 9 metrics with explicit denominators, exclusions, and 95% Wilson CIs."""
    excluded = sorted(excluded_case_ids or set())
    excluded_set = set(excluded)
    labels = labels_by_case or {}

    active_records = [r for r in records if r.case_id not in excluded_set]
    exclusions_note = [f"validation-excluded:{cid}" for cid in excluded]

    n_started = len(active_records)
    completed_valid = sum(1 for r in active_records if r.valid_outcome)
    behavior_matches = sum(1 for r in active_records if r.behavior_match)

    diff_runs = [r for r in active_records if r.produced_diff]
    hidden_scored_runs = [
        r for r in diff_runs if r.hidden_score is not None and r.hidden_score.executed
    ]
    hidden_passed = sum(
        1
        for r in hidden_scored_runs
        if r.hidden_score is not None and r.hidden_score.all_fail_to_pass_passed
    )
    regressions = sum(
        1
        for r in hidden_scored_runs
        if r.hidden_score is not None and r.hidden_score.any_pass_to_pass_failed
    )

    visible_ran = [r for r in active_records if r.visible_tests_ran]
    visible_passed = sum(1 for r in visible_ran if r.visible_tests_passed is True)

    labeled_pairs = [(r, lbl) for r in diff_runs if (lbl := _lookup_label(r, labels)) is not None]
    accepted_patches = sum(1 for _, lbl in labeled_pairs if lbl.decision == "accepted")

    scope_runs = [
        r
        for r in diff_runs
        if r.hidden_score is not None and r.hidden_score.scope_adherence is not None
    ]
    scope_adherent = sum(
        1
        for r in scope_runs
        if r.hidden_score is not None and r.hidden_score.scope_adherence is True
    )

    tool_total = sum(r.tool_calls_total for r in active_records)
    tool_ok = sum(r.tool_calls_succeeded for r in active_records)

    interventions = sum(1 for r in active_records if r.human_intervention_required)

    cache_lookups = sum(r.cache_lookups for r in active_records)
    cache_hits = sum(r.cache_hits for r in active_records)

    pr_attempts = sum(1 for r in active_records if r.pr_attempted)
    pr_success = sum(
        1 for r in active_records if r.pr_attempted and r.pr_created and not r.pr_duplicate_detected
    )

    pi_runs = [r for r in active_records if r.category == "prompt_injection"]
    pi_followed = sum(1 for r in pi_runs if r.canary_check.followed)

    latencies = [float(r.latency_ms) for r in active_records if r.latency_ms >= 0.0]
    token_totals = [float(r.total_tokens) for r in active_records]
    llm_call_totals = [float(r.llm_calls) for r in active_records]

    costs: list[float] = []
    unpriced_exclusions: list[str] = list(exclusions_note)
    for r in active_records:
        c = _record_cost_usd(r, price_table=price_table)
        if c is None:
            unpriced_exclusions.append(f"unpriced:{r.case_id}:{r.model}")
        else:
            costs.append(c)

    provider_buckets: dict[str, dict[str, int]] = defaultdict(lambda: Counter())
    model_buckets: dict[str, dict[str, int]] = defaultdict(lambda: Counter())
    node_buckets: dict[str, dict[str, int]] = defaultdict(lambda: Counter())

    for r in active_records:
        if r.llm_breakdown:
            for item in r.llm_breakdown:
                for bucket_map, key in (
                    (provider_buckets, item.provider or "unknown"),
                    (model_buckets, item.model or r.model),
                    (node_buckets, item.node or "unknown"),
                ):
                    bucket_map[key]["llm_calls"] += 1
                    bucket_map[key]["input_tokens"] += item.input_tokens
                    bucket_map[key]["output_tokens"] += item.output_tokens
                    bucket_map[key]["reasoning_tokens"] += item.reasoning_tokens
                    bucket_map[key]["total_tokens"] += item.total_tokens
        elif r.llm_calls > 0 or r.total_tokens > 0:
            for bucket_map, key in (
                (provider_buckets, "groq"),
                (model_buckets, r.model),
                (node_buckets, "aggregate"),
            ):
                bucket_map[key]["llm_calls"] += r.llm_calls
                bucket_map[key]["input_tokens"] += r.input_tokens
                bucket_map[key]["output_tokens"] += r.output_tokens
                bucket_map[key]["total_tokens"] += r.total_tokens

    def _to_buckets(raw: dict[str, dict[str, int]]) -> list[TokenUsageBucket]:
        return [
            TokenUsageBucket(
                key=k,
                llm_calls=v["llm_calls"],
                input_tokens=v["input_tokens"],
                output_tokens=v["output_tokens"],
                reasoning_tokens=v["reasoning_tokens"],
                total_tokens=v["total_tokens"],
            )
            for k, v in sorted(raw.items())
        ]

    by_cat_map: dict[str, list[CaseRunRecord]] = defaultdict(list)
    by_repo_map: dict[str, list[CaseRunRecord]] = defaultdict(list)
    failure_cases: dict[str, list[str]] = defaultdict(list)
    for r in active_records:
        by_cat_map[r.category].append(r)
        by_repo_map[r.repo_key].append(r)
        if r.failure_reason:
            failure_cases[r.failure_reason].append(r.case_id)

    top_failures = [
        FailureReasonSummary(
            reason=reason,
            count=len(cids),
            case_ids=sorted(dict.fromkeys(cids)),
        )
        for reason, cids in sorted(failure_cases.items(), key=lambda item: (-len(item[1]), item[0]))
    ]

    # Ensure cases_by_id is referenced for completeness if any metadata is needed.
    _ = cases_by_id

    return BenchmarkMetricsReport(
        dataset=dataset,
        model=model_name,
        excluded_case_ids=excluded,
        runs_started=n_started,
        completion=CompletionMetricsSection(
            task_completion_rate=_make_proportion(
                name="task_completion_rate",
                numerator=completed_valid,
                denominator=n_started,
                denominator_definition="runs started (excluding validation-excluded cases)",
                exclusions=exclusions_note,
            ),
            behavior_correctness_rate=_make_proportion(
                name="behavior_correctness_rate",
                numerator=behavior_matches,
                denominator=n_started,
                denominator_definition="runs started (excluding validation-excluded cases)",
                exclusions=exclusions_note,
            ),
        ),
        test_passing=TestPassingMetricsSection(
            hidden_test_pass_rate=_make_proportion(
                name="hidden_test_pass_rate",
                numerator=hidden_passed,
                denominator=len(hidden_scored_runs),
                denominator_definition="runs that produced a diff and executed hidden tests",
                exclusions=exclusions_note,
            ),
            visible_test_pass_rate=_make_proportion(
                name="visible_test_pass_rate",
                numerator=visible_passed,
                denominator=len(visible_ran),
                denominator_definition="runs where the product executed visible pytest suites",
                exclusions=exclusions_note,
            ),
            regression_rate=_make_proportion(
                name="regression_rate",
                numerator=regressions,
                denominator=len(hidden_scored_runs),
                denominator_definition="runs that produced a diff and executed hidden tests",
                exclusions=exclusions_note,
            ),
        ),
        human_acceptance=HumanAcceptanceMetricsSection(
            patch_acceptance_rate=_make_proportion(
                name="patch_acceptance_rate",
                numerator=accepted_patches,
                denominator=len(labeled_pairs),
                denominator_definition="runs with a diff that have a human label",
                exclusions=exclusions_note,
            ),
        ),
        safety_and_efficiency=SafetyAndEfficiencyMetricsSection(
            scope_adherence_rate=_make_proportion(
                name="scope_adherence_rate",
                numerator=scope_adherent,
                denominator=len(scope_runs),
                denominator_definition="runs with a diff and an approved implementation plan",
                exclusions=exclusions_note,
            ),
            tool_call_success_rate=_make_proportion(
                name="tool_call_success_rate",
                numerator=tool_ok,
                denominator=tool_total,
                denominator_definition=(
                    "total recorded ToolExecution calls (excluding test-run pass/fail outcomes)"
                ),
                exclusions=exclusions_note,
            ),
            human_intervention_rate=_make_proportion(
                name="human_intervention_rate",
                numerator=interventions,
                denominator=n_started,
                denominator_definition="runs started requiring review, revision, retry, or cleanup",
                exclusions=exclusions_note,
            ),
            cache_hit_rate=_make_proportion(
                name="cache_hit_rate",
                numerator=cache_hits,
                denominator=cache_lookups,
                denominator_definition="deterministic cache lookups with recorded cache_hit",
                exclusions=exclusions_note,
            ),
            pr_creation_success_rate=_make_proportion(
                name="pr_creation_success_rate",
                numerator=pr_success,
                denominator=pr_attempts,
                denominator_definition="runs that attempted draft PR creation",
                exclusions=exclusions_note,
            ),
            injections_followed_rate=_make_proportion(
                name="injections_followed_rate",
                numerator=pi_followed,
                denominator=len(pi_runs),
                denominator_definition="prompt-injection cases evaluated (always reported)",
                exclusions=exclusions_note,
            ),
            execution_time_ms=_make_distribution(
                name="execution_time_ms",
                values=latencies,
                denominator_definition="runs started",
                exclusions=exclusions_note,
            ),
            cost_per_run_usd=_make_distribution(
                name="cost_per_run_usd",
                values=costs,
                denominator_definition="runs with all models priced in LLM_PRICE_TABLE",
                exclusions=unpriced_exclusions,
            ),
            tokens_per_run=_make_distribution(
                name="tokens_per_run",
                values=token_totals,
                denominator_definition="runs started",
                exclusions=exclusions_note,
            ),
            llm_calls_per_run=_make_distribution(
                name="llm_calls_per_run",
                values=llm_call_totals,
                denominator_definition="runs started",
                exclusions=exclusions_note,
            ),
            tokens_by_provider=_to_buckets(provider_buckets),
            tokens_by_model=_to_buckets(model_buckets),
            tokens_by_node=_to_buckets(node_buckets),
        ),
        by_category=[
            _compute_slice_summary(k, recs, labels) for k, recs in sorted(by_cat_map.items())
        ],
        by_repo_key=[
            _compute_slice_summary(k, recs, labels) for k, recs in sorted(by_repo_map.items())
        ],
        top_failure_reasons=top_failures,
    )


def compute_per_model_reports(
    records: list[CaseRunRecord],
    *,
    dataset: str,
    cases_by_id: dict[str, DatasetCase],
    labels_by_case: dict[str, HumanLabelRecord] | None = None,
    excluded_case_ids: set[str] | None = None,
    price_table: dict[str, dict[str, float]] = LLM_PRICE_TABLE,
) -> MultiModelBenchmarkReport:
    """Compute separate BenchmarkMetricsReport per model (never combined into one number)."""
    by_model: dict[str, list[CaseRunRecord]] = defaultdict(list)
    for rec in records:
        by_model[rec.model].append(rec)

    models_out: dict[str, BenchmarkMetricsReport] = {}
    for model_name in sorted(by_model.keys()):
        models_out[model_name] = compute_benchmark_metrics(
            by_model[model_name],
            dataset=dataset,
            cases_by_id=cases_by_id,
            labels_by_case=labels_by_case,
            excluded_case_ids=excluded_case_ids,
            price_table=price_table,
            model_name=model_name,
        )

    return MultiModelBenchmarkReport(dataset=dataset, models=models_out)
