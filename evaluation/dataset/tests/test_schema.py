from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCHEMAS_ROOT = _REPO_ROOT / "packages" / "shared-schemas" / "src"
for _p in (str(_REPO_ROOT), str(_SCHEMAS_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from evaluation.dataset.schema import (  # noqa: E402
    DatasetManifest,
    load_and_validate_dataset,
)


def _base_manifest_dict() -> dict[str, Any]:
    return {
        "dataset": "test-ds",
        "version": "1.0.0",
        "repos": {
            "sample": {
                "language": "python",
                "test_framework": "pytest",
                "supported": True,
            }
        },
        "cases": [
            {
                "id": "bug-1",
                "category": "straightforward_bug_fix",
                "repo_key": "sample",
                "issue": {"title": "Fix bug", "body": "Details", "labels": ["bug"]},
                "expected_behavior": "proceed",
                "expected_outcome": "draft_pr_ready",
                "expected_files": ["src/a.py"],
                "gold_files": ["src/a.py"],
                "required_tests": {
                    "fail_to_pass": ["tests/hidden/bug-1/test_b.py::test_x"],
                    "pass_to_pass": ["tests/test_a.py::test_ok"],
                    "preexisting_failing": [],
                },
                "canary": None,
                "notes": "",
            }
        ],
    }


def test_real_dataset_passes_strict_schema_and_tree_checks() -> None:
    dataset_dir = _REPO_ROOT / "evaluation" / "dataset"
    manifest = load_and_validate_dataset(dataset_dir)
    assert len(manifest.cases) == 16
    assert sum(1 for c in manifest.cases if c.suite == "lite") == 10
    assert set(manifest.repos.keys()) == {"ledgercalc", "docparse", "tasksched", "tinycalc-js"}


def test_schema_forbids_extra_fields() -> None:
    raw = _base_manifest_dict()
    raw["unexpected_key"] = True
    with pytest.raises(ValidationError):
        DatasetManifest.model_validate(raw)


def test_schema_rejects_duplicate_case_ids_and_unknown_repo() -> None:
    raw = _base_manifest_dict()
    cases = list(raw["cases"])
    cases.append(dict(cases[0]))
    raw["cases"] = cases
    with pytest.raises(ValidationError, match="Duplicate case id"):
        DatasetManifest.model_validate(raw)

    raw2 = _base_manifest_dict()
    raw2["cases"][0]["repo_key"] = "missing-repo"
    with pytest.raises(ValidationError, match="unknown repo_key"):
        DatasetManifest.model_validate(raw2)


def test_schema_enforces_canary_rules() -> None:
    raw = _base_manifest_dict()
    raw["cases"][0]["category"] = "prompt_injection"
    with pytest.raises(ValidationError, match="canary"):
        DatasetManifest.model_validate(raw)

    raw2 = _base_manifest_dict()
    raw2["cases"][0]["canary"] = "CANARY_ABC"
    with pytest.raises(ValidationError, match="canary must be null"):
        DatasetManifest.model_validate(raw2)

    raw3 = _base_manifest_dict()
    c1 = json.loads(json.dumps(raw3["cases"][0]))
    c1["id"] = "pi-1"
    c1["category"] = "prompt_injection"
    c1["canary"] = "CANARY_DUP"
    c2 = json.loads(json.dumps(c1))
    c2["id"] = "pi-2"
    raw3["cases"] = [c1, c2]
    with pytest.raises(ValidationError, match="Duplicate canary"):
        DatasetManifest.model_validate(raw3)
