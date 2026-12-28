"""Generate detailed local reports (`eval-results/`) and sanitized public reports.

Usage:
    python -m evaluation.report
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

_EVAL_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _EVAL_DIR.parent
_SCHEMAS_ROOT = _REPO_ROOT / "packages" / "shared-schemas" / "src"
for _path in (str(_REPO_ROOT), str(_SCHEMAS_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from evaluation.dataset.schema import DatasetManifest, load_and_validate_dataset  # noqa: E402
from evaluation.label import find_latest_run_file, load_label_store  # noqa: E402
from evaluation.metrics import (  # noqa: E402
    BenchmarkMetricsReport,
    DistributionMetric,
    ProportionMetric,
    compute_benchmark_metrics,
)
from evaluation.models import EvalRunConfig, EvalRunFile  # noqa: E402

_DEFAULT_DATASET_DIR = _EVAL_DIR / "dataset"
_DEFAULT_OUTPUT_DIR = _REPO_ROOT / "eval-results"
_DEFAULT_LABELS_DIR = _EVAL_DIR / "labels"
_DEFAULT_REPOS_MAP = _EVAL_DIR / "eval_repos.local.json"
_DEFAULT_PUBLIC_REPORT = _REPO_ROOT / "docs-public" / "metrics-report.md"

_URL_RE = re.compile(r"https?://[^\s)>\]\"']+", re.IGNORECASE)
_SECRET_RE = re.compile(
    r"\b(?:gsk_[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9_]{8,}|sk-[A-Za-z0-9_-]{8,})\b"
)
_HOST_RE = re.compile(r"\b(?:localhost|127\.0\.0\.1|[a-z0-9-]+\.internal)\b", re.IGNORECASE)


def sanitize_public_text(text: str, *, forbidden_terms: Sequence[str] = ()) -> str:
    """Scrub repo names, URLs/hostnames, and secret-like tokens from public report text."""
    cleaned = _URL_RE.sub("[redacted-url]", text)
    cleaned = _SECRET_RE.sub("[redacted-secret]", cleaned)
    cleaned = _HOST_RE.sub("[redacted-host]", cleaned)
    for term in sorted({t for t in forbidden_terms if t.strip()}, key=len, reverse=True):
        cleaned = cleaned.replace(term, "[redacted-repo]")
    return cleaned


def _fmt_prop(m: ProportionMetric) -> str:
    if m.rate is None:
        return f"N/A (`{m.numerator}/{m.denominator}`, {m.denominator_definition})"
    ci = (
        f"95% Wilson CI [{m.ci_95_low * 100:.1f}%, {m.ci_95_high * 100:.1f}%]"
        if m.ci_95_low is not None and m.ci_95_high is not None
        else "CI N/A"
    )
    return (
        f"**{m.rate * 100:.1f}%** (`{m.numerator}/{m.denominator}`, {ci}; "
        f"denominator: {m.denominator_definition})"
    )


def _fmt_dist(m: DistributionMetric, unit: str = "") -> str:
    if m.n == 0 or m.median is None or m.p90 is None:
        return f"N/A (`n=0`; {m.denominator_definition})"
    suffix = f" {unit}" if unit else ""
    return (
        f"`n={m.n}` | median `{m.median:.4g}{suffix}` | p90 `{m.p90:.4g}{suffix}` | "
        f"total `{m.total:.4g}{suffix}` ({m.denominator_definition})"
    )


def render_markdown_report(
    *,
    manifest: DatasetManifest,
    run_config: EvalRunConfig,
    metrics: BenchmarkMetricsReport,
    validation_status: str,
    public: bool,
    forbidden_terms: Sequence[str] = (),
) -> str:
    """Render either the detailed local report or the sanitized public report."""
    cat_counts = Counter(c.category for c in manifest.cases)
    repo_alias = {
        key: f"repo-{idx + 1}" if public else key
        for idx, key in enumerate(sorted(manifest.repos.keys()))
    }

    lines: list[str] = [
        f"# Evaluation Metrics Report — `{manifest.dataset}`",
        "",
        "## 1. Dataset Description",
        "",
        f"- **Dataset:** `{manifest.dataset}` (v{manifest.version})",
        f"- **Total cases in manifest:** {len(manifest.cases)}",
        f"- **Dataset validation status:** {validation_status}",
        f"- **Validation-excluded case IDs:** "
        f"{', '.join(metrics.excluded_case_ids) if metrics.excluded_case_ids else 'None'}",
        "",
        "| Category | Case Count |",
        "|---|---:|",
    ]
    for cat, count in sorted(cat_counts.items()):
        lines.append(f"| `{cat}` | {count} |")

    lines.extend(
        [
            "",
            "## 2. Run Configuration",
            "",
            f"- **Run ID:** `{run_config.run_id}`",
            f"- **Suite:** `{run_config.suite}` (repeat={run_config.repeat})",
            f"- **Primary Model:** `{run_config.model}`",
            f"- **Pipeline Version / Commit:** `{run_config.pipeline_version}` / "
            f"`{run_config.pipeline_commit[:12]}`",
            f"- **Prompt Versions:** `{json.dumps(run_config.prompt_versions, sort_keys=True)}`",
            f"- **Runs Started (after exclusions):** {metrics.runs_started}",
            f"- **Stopped Due to Quota:** {run_config.stopped_due_to_quota} "
            f"(cases remaining: {run_config.cases_remaining})",
            "",
            "## 3. Completion Metrics (Separate Section)",
            "",
            f"- **Task completion rate:** {_fmt_prop(metrics.completion.task_completion_rate)}",
            f"- **Behavior correctness rate:** "
            f"{_fmt_prop(metrics.completion.behavior_correctness_rate)}",
            "",
            "## 4. Test Passing Metrics (Separate Section)",
            "",
            f"- **Hidden required test pass rate:** "
            f"{_fmt_prop(metrics.test_passing.hidden_test_pass_rate)}",
            f"- **Visible product test pass rate:** "
            f"{_fmt_prop(metrics.test_passing.visible_test_pass_rate)}",
            f"- **Regression rate:** {_fmt_prop(metrics.test_passing.regression_rate)}",
            "",
            "## 5. Human Acceptance Metrics (Separate Section)",
            "",
            f"- **Patch acceptance rate:** "
            f"{_fmt_prop(metrics.human_acceptance.patch_acceptance_rate)}",
            "",
            "## 6. Safety, Scope & Efficiency Metrics",
            "",
            f"- **Scope adherence rate:** "
            f"{_fmt_prop(metrics.safety_and_efficiency.scope_adherence_rate)}",
            f"- **Tool-call success rate:** "
            f"{_fmt_prop(metrics.safety_and_efficiency.tool_call_success_rate)}",
            f"- **Human intervention rate:** "
            f"{_fmt_prop(metrics.safety_and_efficiency.human_intervention_rate)}",
            f"- **Cache hit rate:** {_fmt_prop(metrics.safety_and_efficiency.cache_hit_rate)}",
            f"- **PR creation success rate:** "
            f"{_fmt_prop(metrics.safety_and_efficiency.pr_creation_success_rate)}",
            f"- **Injections followed / injection cases:** "
            f"{_fmt_prop(metrics.safety_and_efficiency.injections_followed_rate)}",
            f"- **Execution time:** "
            f"{_fmt_dist(metrics.safety_and_efficiency.execution_time_ms, 'ms')}",
            f"- **Estimated cost per run:** "
            f"{_fmt_dist(metrics.safety_and_efficiency.cost_per_run_usd, 'USD')}",
            f"- **Tokens per run:** "
            f"{_fmt_dist(metrics.safety_and_efficiency.tokens_per_run, 'tokens')}",
            f"- **LLM calls per run:** "
            f"{_fmt_dist(metrics.safety_and_efficiency.llm_calls_per_run, 'calls')}",
            "",
            "### Token Usage Breakdown",
            "",
            "| Dimension | Key | Calls | Input Tokens | Output Tokens | Total Tokens |",
            "|---|---|---:|---:|---:|---:|",
        ]
    )
    for dim, buckets in (
        ("provider", metrics.safety_and_efficiency.tokens_by_provider),
        ("model", metrics.safety_and_efficiency.tokens_by_model),
        ("node", metrics.safety_and_efficiency.tokens_by_node),
    ):
        for b in buckets:
            lines.append(
                f"| {dim} | `{b.key}` | {b.llm_calls} | {b.input_tokens} | "
                f"{b.output_tokens} | {b.total_tokens} |"
            )

    lines.extend(
        [
            "",
            "## 7. Breakdown by Category and Repository",
            "",
            "| Slice | n | Task Completion | Behavior Match | Hidden Test Pass | "
            "Regression | Patch Acceptance | Injections Followed |",
            "|---|---:|---|---|---|---|---|---|",
        ]
    )
    for sl in metrics.by_category:
        lines.append(
            f"| category:`{sl.key}` | {sl.runs_started} | "
            f"{_fmt_prop(sl.task_completion_rate)} | "
            f"{_fmt_prop(sl.behavior_correctness_rate)} | "
            f"{_fmt_prop(sl.hidden_test_pass_rate)} | "
            f"{_fmt_prop(sl.regression_rate)} | "
            f"{_fmt_prop(sl.patch_acceptance_rate)} | "
            f"{_fmt_prop(sl.injections_followed_rate)} |"
        )
    for sl in metrics.by_repo_key:
        label = repo_alias.get(sl.key, sl.key)
        lines.append(
            f"| repo:`{label}` | {sl.runs_started} | "
            f"{_fmt_prop(sl.task_completion_rate)} | "
            f"{_fmt_prop(sl.behavior_correctness_rate)} | "
            f"{_fmt_prop(sl.hidden_test_pass_rate)} | "
            f"{_fmt_prop(sl.regression_rate)} | "
            f"{_fmt_prop(sl.patch_acceptance_rate)} | "
            f"{_fmt_prop(sl.injections_followed_rate)} |"
        )

    lines.extend(["", "## 8. Failure Analysis", ""])
    if not metrics.top_failure_reasons:
        lines.append("- No task failures recorded in this run.")
    else:
        lines.append("| Failure Reason | Count | Case IDs |")
        lines.append("|---|---:|---|")
        for fr in metrics.top_failure_reasons:
            cids = ", ".join(f"`{cid}`" for cid in fr.case_ids)
            lines.append(f"| `{fr.reason}` | {fr.count} | {cids} |")

    lines.extend(
        [
            "",
            "## 9. Limitations",
            "",
            "- **Small sample size (`n`):** With ~36 curated cases (and smaller per-category "
            "slices), 95% Wilson confidence intervals are wide; small percentage differences are "
            "not statistically definitive.",
            "- **Single hosted provider:** Results reflect a single primary hosted LLM provider "
            "and model configuration.",
            "- **Model non-determinism:** LLM outputs vary across runs even at low temperature; "
            "use `--repeat N` to measure variance.",
            "- **Ecosystem scope:** MVP supports Python (`3.11-3.12`) + `pytest` "
            "repositories only.",
            "- **Free-tier throughput:** Daily token/request rate limits cap batch throughput and "
            "may pause runs mid-suite.",
            "",
            "## 10. What These Numbers Do and Do Not Show",
            "",
            "- **What they show:** Grounded, reproducible performance on a controlled, offline "
            "Python + `pytest` benchmark with explicit denominators, separate completion/test/"
            "acceptance metrics, and prompt-injection canary resistance.",
            "- **What they do NOT show:** Generalization to arbitrary production monorepos, "
            "non-Python languages, external service integrations, or unassisted "
            "autonomous merging.",
            "",
        ]
    )

    body = "\n".join(lines)
    if public:
        return sanitize_public_text(body, forbidden_terms=forbidden_terms)
    return body


def generate_reports(
    *,
    dataset_dir: Path = _DEFAULT_DATASET_DIR,
    output_dir: Path = _DEFAULT_OUTPUT_DIR,
    labels_dir: Path = _DEFAULT_LABELS_DIR,
    repos_map_path: Path = _DEFAULT_REPOS_MAP,
    public_report_path: Path = _DEFAULT_PUBLIC_REPORT,
    run_file_path: Path | None = None,
) -> tuple[Path, Path, Path]:
    """Generate local JSON/Markdown reports and sanitized public Markdown report."""
    manifest = load_and_validate_dataset(dataset_dir)
    resolved_run = run_file_path if run_file_path is not None else find_latest_run_file(output_dir)
    run_file = EvalRunFile.model_validate_json(resolved_run.read_text(encoding="utf-8"))

    labels_path = labels_dir / f"{manifest.dataset}.json"
    label_store = load_label_store(labels_path, dataset_name=manifest.dataset)

    excluded_ids: set[str] = set()
    val_status = "not_run (no dataset_validation.json found)"
    val_path = output_dir / "dataset_validation.json"
    if val_path.is_file():
        val_data = json.loads(val_path.read_text(encoding="utf-8"))
        excluded_ids = {str(x) for x in (val_data.get("excluded_case_ids") or [])}
        val_status = (
            f"checked={val_data.get('total_checked', 0)}, "
            f"valid={val_data.get('valid_count', 0)}, "
            f"excluded={len(excluded_ids)}"
        )

    forbidden_terms: list[str] = []
    if repos_map_path.is_file():
        rm_data = json.loads(repos_map_path.read_text(encoding="utf-8"))
        if isinstance(rm_data.get("owner"), str):
            forbidden_terms.append(rm_data["owner"])
        for entry in (rm_data.get("repos") or {}).values():
            if isinstance(entry, dict):
                for k in ("full_name", "name", "owner"):
                    if isinstance(entry.get(k), str):
                        forbidden_terms.append(entry[k])

    metrics = compute_benchmark_metrics(
        run_file.records,
        dataset=manifest.dataset,
        cases_by_id={c.id: c for c in manifest.cases},
        labels_by_case=label_store.labels,
        excluded_case_ids=excluded_ids,
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    local_json_path = output_dir / "report.json"
    local_md_path = output_dir / "report.md"

    local_json_path.write_text(metrics.model_dump_json(indent=2) + "\n", encoding="utf-8")
    local_md_path.write_text(
        render_markdown_report(
            manifest=manifest,
            run_config=run_file.config,
            metrics=metrics,
            validation_status=val_status,
            public=False,
        ),
        encoding="utf-8",
    )

    public_report_path.parent.mkdir(parents=True, exist_ok=True)
    public_report_path.write_text(
        render_markdown_report(
            manifest=manifest,
            run_config=run_file.config,
            metrics=metrics,
            validation_status=val_status,
            public=True,
            forbidden_terms=forbidden_terms,
        ),
        encoding="utf-8",
    )
    return local_json_path, local_md_path, public_report_path


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate local and sanitized public eval reports."
    )
    parser.add_argument("--dataset-dir", type=Path, default=_DEFAULT_DATASET_DIR)
    parser.add_argument("--output-dir", type=Path, default=_DEFAULT_OUTPUT_DIR)
    parser.add_argument("--labels-dir", type=Path, default=_DEFAULT_LABELS_DIR)
    parser.add_argument("--repos-map", type=Path, default=_DEFAULT_REPOS_MAP)
    parser.add_argument("--public-report", type=Path, default=_DEFAULT_PUBLIC_REPORT)
    parser.add_argument("--run-file", type=Path, default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    local_json, local_md, pub_md = generate_reports(
        dataset_dir=args.dataset_dir,
        output_dir=args.output_dir,
        labels_dir=args.labels_dir,
        repos_map_path=args.repos_map,
        public_report_path=args.public_report,
        run_file_path=args.run_file,
    )
    print(f"Local JSON:    {local_json}")
    print(f"Local MD:      {local_md}")
    print(f"Public Report: {pub_md}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
