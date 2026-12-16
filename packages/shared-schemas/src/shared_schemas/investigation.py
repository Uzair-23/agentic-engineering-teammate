from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

InvestigationOutcome = Literal["investigated", "needs_clarification", "out_of_scope"]


class RelevantFile(BaseModel):
    """Repository file identified as relevant to the investigated issue."""

    path: str = Field(min_length=1)
    reason: str = Field(min_length=1)


class CodeEvidence(BaseModel):
    """Bounded code snippet from a repository file supporting investigation claims."""

    id: str = Field(min_length=1)
    path: str = Field(min_length=1)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    snippet: str
    verified: bool = False

    @model_validator(mode="after")
    def _validate_line_range(self) -> CodeEvidence:
        if self.end_line < self.start_line:
            raise ValueError("end_line must be >= start_line")
        return self


class InvestigationFact(BaseModel):
    """Verified factual statement linked to one or more CodeEvidence IDs."""

    statement: str = Field(min_length=1)
    evidence_ids: list[str] = Field(min_length=1)


class InvestigationHypothesis(BaseModel):
    """Root-cause hypothesis linked to evidence IDs.

    Note: `confidence` is a model-assigned heuristic estimate, not a calibrated
    statistical probability.
    """

    description: str = Field(min_length=1)
    evidence_ids: list[str] = Field(default_factory=list)
    confidence: float = Field(
        ge=0.0,
        le=1.0,
        description=(
            "Model-estimated heuristic confidence in [0.0, 1.0]; not a calibrated probability."
        ),
    )


class InvestigationRunMetadata(BaseModel):
    """Execution metadata recorded for an investigation run."""

    llm_calls: int = Field(ge=0)
    tokens: int = Field(ge=0)
    model: str = Field(min_length=1)
    prompt_version: str = Field(min_length=1)
    commit_sha: str | None = None


class InvestigationReport(BaseModel):
    """Structured investigation report produced by Phase 3 investigation workflow."""

    outcome: InvestigationOutcome
    issue_summary: str = Field(min_length=1)
    expected_behavior: str = Field(default="")
    observed_behavior: str = Field(default="")
    relevant_files: list[RelevantFile] = Field(default_factory=list)
    evidence: list[CodeEvidence] = Field(default_factory=list)
    facts: list[InvestigationFact] = Field(default_factory=list)
    hypotheses: list[InvestigationHypothesis] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)
    recommended_next_step: str = Field(min_length=1)
    metadata: InvestigationRunMetadata

    @model_validator(mode="after")
    def _validate_evidence_references(self) -> InvestigationReport:
        evidence_ids = [item.id for item in self.evidence]
        if len(evidence_ids) != len(set(evidence_ids)):
            raise ValueError("evidence IDs must be unique")
        known = set(evidence_ids)

        for fact in self.facts:
            missing = [eid for eid in fact.evidence_ids if eid not in known]
            if missing:
                raise ValueError(f"fact references unknown evidence IDs: {missing}")

        for hyp in self.hypotheses:
            missing = [eid for eid in hyp.evidence_ids if eid not in known]
            if missing:
                raise ValueError(f"hypothesis references unknown evidence IDs: {missing}")

        return self
