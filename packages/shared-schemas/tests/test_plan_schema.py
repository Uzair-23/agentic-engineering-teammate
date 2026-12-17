from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from shared_schemas import (
    ImplementationPlan,
    PlanArtifactMetadata,
    PlanFileChange,
    PlanRisk,
    PlanStep,
    PlanTest,
    PlanValidationResult,
    compute_plan_hash,
)


def _valid_plan_payload() -> dict[str, Any]:
    return {
        "objective": "Handle empty string in truncate()",
        "summary": "Guard empty input before indexing and add unit tests.",
        "steps": [
            {
                "id": "step-1",
                "type": "inspect",
                "description": "Inspect truncate() edge cases",
                "files": ["src/textkit/slicing.py"],
            },
            {
                "id": "step-2",
                "type": "modify",
                "description": "Return empty string when text is empty",
                "files": ["src/textkit/slicing.py"],
            },
            {
                "id": "step-3",
                "type": "test",
                "description": "Add regression test for empty string",
                "files": ["tests/test_slicing.py"],
            },
        ],
        "files_to_change": [
            {
                "path": "src/textkit/slicing.py",
                "change": "modify",
                "reason": "Avoid IndexError when text is empty",
            }
        ],
        "tests": [
            {
                "path": "tests/test_slicing.py",
                "action": "update",
                "description": "Cover truncate('', 5)",
            }
        ],
        "test_commands": ["pytest tests/test_slicing.py"],
        "risks": [
            {
                "description": "Callers relying on IndexError could see empty string instead",
                "mitigation": "Match documented empty-input behavior and add unit tests",
            }
        ],
        "assumptions": ["Existing callers expect a string return value for empty input"],
    }


def test_implementation_plan_validates_and_hashes_deterministically() -> None:
    payload = _valid_plan_payload()
    plan = ImplementationPlan.model_validate(payload)

    assert plan.objective == "Handle empty string in truncate()"
    assert len(plan.steps) == 3

    hash1 = compute_plan_hash(plan)
    hash2 = compute_plan_hash(ImplementationPlan.model_validate(payload))
    assert len(hash1) == 64
    assert hash1 == hash2

    modified = plan.model_copy(update={"summary": "Slightly different summary"})
    assert compute_plan_hash(modified) != hash1


def test_implementation_plan_forbids_extra_fields_on_all_models() -> None:
    payload = _valid_plan_payload()
    payload["unexpected_root_field"] = "boom"
    with pytest.raises(ValidationError):
        ImplementationPlan.model_validate(payload)

    with pytest.raises(ValidationError):
        PlanStep(
            id="s1",
            type="inspect",
            description="Inspect",
            files=[],
            extra_field="nope",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        PlanFileChange(
            path="a.py",
            change="modify",
            reason="fix",
            extra_field="nope",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        PlanTest(
            path="tests/test_a.py",
            action="add",
            description="test",
            extra_field="nope",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError):
        PlanRisk(
            description="risk",
            mitigation="mitigate",
            extra_field="nope",  # type: ignore[call-arg]
        )


def test_implementation_plan_rejects_duplicate_step_ids_and_invalid_literals() -> None:
    payload = _valid_plan_payload()
    steps = list(payload["steps"])
    steps[1] = {**steps[1], "id": "step-1"}
    payload["steps"] = steps

    with pytest.raises(ValidationError, match="step IDs must be unique"):
        ImplementationPlan.model_validate(payload)

    bad_type = _valid_plan_payload()
    bad_steps = list(bad_type["steps"])
    bad_steps[0] = {**bad_steps[0], "type": "deploy"}
    bad_type["steps"] = bad_steps
    with pytest.raises(ValidationError):
        ImplementationPlan.model_validate(bad_type)


def test_plan_artifact_metadata_strict_validation() -> None:
    plan = ImplementationPlan.model_validate(_valid_plan_payload())
    meta = PlanArtifactMetadata(
        version=1,
        plan=plan,
        content_hash=compute_plan_hash(plan),
        validation=PlanValidationResult(valid=True, blocking_errors=[], warnings=["no tests"]),
        commit_sha="a" * 40,
        revision_round=0,
    )
    assert meta.version == 1
    assert meta.validation.warnings == ["no tests"]

    with pytest.raises(ValidationError):
        PlanArtifactMetadata.model_validate({**meta.model_dump(mode="json"), "extra": 1})
