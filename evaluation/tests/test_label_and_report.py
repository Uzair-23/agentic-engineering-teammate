from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCHEMAS_ROOT = _REPO_ROOT / "packages" / "shared-schemas" / "src"
for _p in (str(_REPO_ROOT), str(_SCHEMAS_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from evaluation.dataset.schema import load_and_validate_dataset  # noqa: E402
from evaluation.label import format_case_for_labeling, label_run_interactively  # noqa: E402
from evaluation.models import CaseRunRecord, EvalRunConfig, EvalRunFile  # noqa: E402
from evaluation.report import generate_reports, sanitize_public_text  # noqa: E402


def test_blind_labeling_hides_test_and_review_and_stores_no_repo_names(tmp_path: Path) -> None:
    ds_dir = _REPO_ROOT / "evaluation" / "dataset"
    manifest = load_and_validate_dataset(ds_dir)
    cases_by_id = {c.id: c for c in manifest.cases}
    case = cases_by_id["bug-01-rounding-half-up"]

    rec = CaseRunRecord(
        cache_key="bug-01-rounding-half-up::sha::pv::model",
        case_id=case.id,
        category=case.category,
        repo_key=case.repo_key,
        expected_behavior=case.expected_behavior,
        status="completed",
        commit_sha="a" * 40,
        model="openai/gpt-oss-120b",
        pipeline_version="phase9-v1",
        valid_outcome=True,
        behavior_match=True,
        produced_diff=True,
        diff_text="--- a/money.py\n+++ b/money.py\n",
        plan_json='{"objective": "fix"}',
        review_json='{"summary": "SECRET_REVIEW_HINT"}',
        visible_tests_ran=True,
        visible_tests_passed=True,
        recorded_at="2026-12-28T00:00:00Z",
    )

    blind_text = format_case_for_labeling(rec, case, blind=True)
    assert "SECRET_REVIEW_HINT" not in blind_text
    assert "Visible Tests Passed" not in blind_text

    non_blind_text = format_case_for_labeling(rec, case, blind=False)
    assert "SECRET_REVIEW_HINT" in non_blind_text

    run_file = EvalRunFile(
        config=EvalRunConfig(
            run_id="run-1",
            dataset=manifest.dataset,
            suite="smoke",
            model="openai/gpt-oss-120b",
            prompt_versions={"investigation": "v1"},
            pipeline_commit="deadbeef",
            pipeline_version="phase9-v1",
            started_at="2026-12-28T00:00:00Z",
        ),
        records=[rec],
    )

    answers = iter(["accepted", "Fixes half-up rounding cleanly."])
    labels_path = tmp_path / "labels" / f"{manifest.dataset}.json"
    store = label_run_interactively(
        run_file=run_file,
        cases_by_id=cases_by_id,
        labels_path=labels_path,
        blind=True,
        input_fn=lambda _p: next(answers),
        output_fn=lambda _s: None,
    )
    assert store.labels[rec.cache_key].decision == "accepted"
    assert store.labels[rec.cache_key].blind is True
    raw_saved = labels_path.read_text(encoding="utf-8")
    assert "agentic-eval-ledgercalc" not in raw_saved
    assert "ledgercalc" not in raw_saved
    assert "Uzair-23" not in raw_saved


def test_report_sanitization_strips_repo_names_hostnames_and_secrets(tmp_path: Path) -> None:
    scrubbed = sanitize_public_text(
        "Repo Uzair-23/agentic-eval-ledgercalc at http://localhost:8000 key gsk_secret123456",
        forbidden_terms=["Uzair-23/agentic-eval-ledgercalc", "Uzair-23"],
    )
    assert "Uzair-23" not in scrubbed
    assert "agentic-eval-ledgercalc" not in scrubbed
    assert "localhost" not in scrubbed
    assert "gsk_secret123456" not in scrubbed

    ds_dir = _REPO_ROOT / "evaluation" / "dataset"
    out_dir = tmp_path / "eval-results"
    (out_dir / "runs").mkdir(parents=True)
    run_file = EvalRunFile(
        config=EvalRunConfig(
            run_id="run-1",
            dataset="agentic-eval-mvp-v1",
            suite="smoke",
            model="openai/gpt-oss-120b",
            prompt_versions={"investigation": "v1"},
            pipeline_commit="deadbeef",
            pipeline_version="phase9-v1",
            started_at="2026-12-28T00:00:00Z",
        ),
        records=[
            CaseRunRecord(
                cache_key="k1",
                case_id="bug-01-rounding-half-up",
                category="straightforward_bug_fix",
                repo_key="ledgercalc",
                expected_behavior="proceed",
                status="completed",
                commit_sha="a" * 40,
                model="openai/gpt-oss-120b",
                pipeline_version="phase9-v1",
                valid_outcome=True,
                behavior_match=True,
                failure_reason=None,
                recorded_at="2026-12-28T00:00:00Z",
            )
        ],
    )
    run_path = out_dir / "runs" / "run-1.json"
    run_path.write_text(run_file.model_dump_json(), encoding="utf-8")

    repos_map = tmp_path / "eval_repos.local.json"
    repos_map.write_text(
        json.dumps(
            {
                "dataset": "agentic-eval-mvp-v1",
                "owner": "PrivateOwnerName",
                "repos": {
                    "ledgercalc": {
                        "owner": "PrivateOwnerName",
                        "name": "agentic-eval-ledgercalc",
                        "full_name": "PrivateOwnerName/agentic-eval-ledgercalc",
                        "base_sha": "a" * 40,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    pub_path = tmp_path / "docs-public" / "metrics-report.md"
    local_json, local_md, pub_md = generate_reports(
        dataset_dir=ds_dir,
        output_dir=out_dir,
        labels_dir=tmp_path / "labels",
        repos_map_path=repos_map,
        public_report_path=pub_path,
        run_file_path=run_path,
    )
    assert local_json.is_file()
    assert local_md.is_file()
    assert pub_md.is_file()

    pub_text = pub_md.read_text(encoding="utf-8")
    assert "PrivateOwnerName" not in pub_text
    assert "agentic-eval-ledgercalc" not in pub_text
    assert "localhost" not in pub_text
    assert "Completion Metrics (Separate Section)" in pub_text
    assert "Test Passing Metrics (Separate Section)" in pub_text
    assert "Human Acceptance Metrics (Separate Section)" in pub_text
    assert "Side-by-Side Per-Model Comparison (Never Combined)" in pub_text
    assert "openai/gpt-oss-120b" in pub_text
    assert "What These Numbers Do and Do Not Show" in pub_text
