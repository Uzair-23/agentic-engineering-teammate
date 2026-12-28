"""Interactive human patch labeling CLI (`python -m evaluation.label [--blind]`).

Stores labels under `evaluation/labels/<dataset>.json` with case IDs only (no repo names).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

_EVAL_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _EVAL_DIR.parent
_SCHEMAS_ROOT = _REPO_ROOT / "packages" / "shared-schemas" / "src"
for _path in (str(_REPO_ROOT), str(_SCHEMAS_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from evaluation.dataset.schema import DatasetCase, load_and_validate_dataset  # noqa: E402
from evaluation.models import (  # noqa: E402
    CaseRunRecord,
    EvalRunFile,
    HumanLabelDecision,
    HumanLabelRecord,
    HumanLabelStore,
)

_DEFAULT_DATASET_DIR = _EVAL_DIR / "dataset"
_DEFAULT_OUTPUT_DIR = _REPO_ROOT / "eval-results"
_DEFAULT_LABELS_DIR = _EVAL_DIR / "labels"
_VALID_DECISIONS: tuple[HumanLabelDecision, ...] = ("accepted", "needs_changes", "rejected")

InputFn = Callable[[str], str]
OutputFn = Callable[[str], None]


def find_latest_run_file(output_dir: Path) -> Path:
    """Return the most recently modified run JSON under `<output_dir>/runs/`."""
    runs_dir = output_dir / "runs"
    if not runs_dir.is_dir():
        raise FileNotFoundError(f"No runs directory found at {runs_dir}")
    candidates = sorted(runs_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not candidates:
        raise FileNotFoundError(f"No run JSON files found in {runs_dir}")
    return candidates[0]


def load_label_store(labels_path: Path, *, dataset_name: str) -> HumanLabelStore:
    """Load human label store or create an empty one."""
    if not labels_path.is_file():
        return HumanLabelStore(
            dataset=dataset_name,
            updated_at=datetime.now(UTC).isoformat(),
            labels={},
        )
    store = HumanLabelStore.model_validate_json(labels_path.read_text(encoding="utf-8"))
    if store.dataset != dataset_name:
        raise ValueError(f"Labels file dataset {store.dataset!r} does not match {dataset_name!r}")
    return store


def save_label_store(labels_path: Path, store: HumanLabelStore) -> None:
    """Atomically write human label store (case IDs only, no repo names)."""
    labels_path.parent.mkdir(parents=True, exist_ok=True)
    store.updated_at = datetime.now(UTC).isoformat()
    tmp_path = labels_path.with_suffix(".json.tmp")
    tmp_path.write_text(store.model_dump_json(indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(labels_path)


def format_case_for_labeling(
    record: CaseRunRecord,
    case: DatasetCase,
    *,
    blind: bool,
) -> str:
    """Format a case's issue, plan, and diff for review; hide test/review if blind=True."""
    lines = [
        "=" * 72,
        f"Case ID: {case.id}  (Category: {case.category}, Model: {record.model})",
        f"Issue Title: {case.issue.title}",
        "Issue Body:",
        case.issue.body,
        "-" * 72,
        "Approved Plan JSON:",
        record.plan_json or "(none)",
        "-" * 72,
        "Produced Diff:",
        record.diff_text or "(empty)",
    ]
    if not blind:
        lines.extend(
            [
                "-" * 72,
                f"Visible Tests Passed: {record.visible_tests_passed}",
                "Review JSON:",
                record.review_json or "(none)",
            ]
        )
    lines.append("=" * 72)
    return "\n".join(lines)


def label_run_interactively(
    *,
    run_file: EvalRunFile,
    cases_by_id: dict[str, DatasetCase],
    labels_path: Path,
    blind: bool = False,
    relabel: bool = False,
    input_fn: InputFn = input,
    output_fn: OutputFn = print,
) -> HumanLabelStore:
    """Prompt for human acceptance labels on produced diffs and persist them."""
    store = load_label_store(labels_path, dataset_name=run_file.config.dataset)

    for rec in run_file.records:
        if not rec.produced_diff:
            continue
        if not relabel and (rec.cache_key in store.labels or rec.case_id in store.labels):
            continue
        case = cases_by_id.get(rec.case_id)
        if case is None:
            continue

        output_fn(format_case_for_labeling(rec, case, blind=blind))

        decision: HumanLabelDecision | None = None
        while decision is None:
            raw = (
                input_fn("Decision [accepted | needs_changes | rejected | skip]: ").strip().lower()
            )
            if raw == "skip":
                break
            if raw in _VALID_DECISIONS:
                decision = raw
            else:
                output_fn("Please enter one of: accepted, needs_changes, rejected, skip.")

        if decision is None:
            continue

        reason = input_fn("Short reason: ").strip()
        store.labels[rec.cache_key] = HumanLabelRecord(
            case_id=rec.case_id,
            cache_key=rec.cache_key,
            decision=decision,
            reason=reason,
            blind=blind,
            labeled_at=datetime.now(UTC).isoformat(),
        )
        save_label_store(labels_path, store)

    return store


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Human patch acceptance labeling CLI.")
    parser.add_argument("--dataset-dir", type=Path, default=_DEFAULT_DATASET_DIR)
    parser.add_argument("--output-dir", type=Path, default=_DEFAULT_OUTPUT_DIR)
    parser.add_argument("--labels-dir", type=Path, default=_DEFAULT_LABELS_DIR)
    parser.add_argument("--run-file", type=Path, default=None)
    parser.add_argument("--blind", action="store_true", help="Hide test results and review.")
    parser.add_argument("--relabel", action="store_true", help="Re-prompt already labeled cases.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    manifest = load_and_validate_dataset(args.dataset_dir)
    cases_by_id = {c.id: c for c in manifest.cases}
    run_path = args.run_file if args.run_file is not None else find_latest_run_file(args.output_dir)
    run_file = EvalRunFile.model_validate_json(run_path.read_text(encoding="utf-8"))
    labels_path = args.labels_dir / f"{manifest.dataset}.json"

    store = label_run_interactively(
        run_file=run_file,
        cases_by_id=cases_by_id,
        labels_path=labels_path,
        blind=bool(args.blind),
        relabel=bool(args.relabel),
    )
    print(f"Saved {len(store.labels)} labels to {labels_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
