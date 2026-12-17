from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

PlanStepType = Literal["inspect", "modify", "create", "test"]
PlanFileChangeType = Literal["modify", "create"]
PlanTestAction = Literal["add", "update"]


class _StrictPlanModel(BaseModel):
    """Base model with extra fields forbidden for strict schema enforcement."""

    model_config = ConfigDict(extra="forbid")


class PlanStep(_StrictPlanModel):
    """Single ordered implementation step inside an implementation plan."""

    id: str = Field(min_length=1)
    type: PlanStepType
    description: str = Field(min_length=1)
    files: list[str]


class PlanFileChange(_StrictPlanModel):
    """Target repository file expected to be modified or created."""

    path: str = Field(min_length=1)
    change: PlanFileChangeType
    reason: str = Field(min_length=1)


class PlanTest(_StrictPlanModel):
    """Test file planned to be added or updated."""

    path: str = Field(min_length=1)
    action: PlanTestAction
    description: str = Field(min_length=1)


class PlanRisk(_StrictPlanModel):
    """Identified risk and its mitigation strategy."""

    description: str = Field(min_length=1)
    mitigation: str = Field(min_length=1)


class ImplementationPlan(_StrictPlanModel):
    """Strict structured implementation plan produced in Phase 4."""

    objective: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    steps: list[PlanStep] = Field(min_length=1)
    files_to_change: list[PlanFileChange]
    tests: list[PlanTest]
    test_commands: list[str]
    risks: list[PlanRisk]
    assumptions: list[str]

    @model_validator(mode="after")
    def _validate_step_ids(self) -> ImplementationPlan:
        step_ids = [step.id for step in self.steps]
        if len(step_ids) != len(set(step_ids)):
            raise ValueError("step IDs must be unique")
        return self


class PlanValidationResult(_StrictPlanModel):
    """Deterministic validation outcome stored alongside an implementation plan."""

    valid: bool
    blocking_errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    repair_attempts: int = Field(default=0, ge=0)


class PlanArtifactMetadata(_StrictPlanModel):
    """Immutable metadata stored for an `implementation_plan` Artifact."""

    version: int = Field(ge=1)
    plan: ImplementationPlan
    content_hash: str = Field(min_length=64, max_length=64)
    validation: PlanValidationResult
    commit_sha: str | None = None
    revision_round: int = Field(default=0, ge=0)


def compute_plan_hash(plan: ImplementationPlan) -> str:
    """Compute a deterministic SHA-256 hex digest over canonical plan JSON."""
    canonical = json.dumps(
        plan.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
