from __future__ import annotations

import pytest
from pydantic import ValidationError

from shared_schemas import (
    CodeEvidence,
    InvestigationFact,
    InvestigationHypothesis,
    InvestigationReport,
    InvestigationRunMetadata,
    RelevantFile,
)


def _metadata() -> InvestigationRunMetadata:
    return InvestigationRunMetadata(
        llm_calls=2,
        tokens=1450,
        model="openai/gpt-oss-120b",
        prompt_version="investigation-v1",
        commit_sha="abc1234",
    )


def test_investigation_report_validates_happy_path_and_confidence_note() -> None:
    report = InvestigationReport(
        outcome="investigated",
        issue_summary="truncate() raises IndexError on empty input",
        expected_behavior="Return empty string",
        observed_behavior="Raises IndexError",
        relevant_files=[RelevantFile(path="src/textkit/slicing.py", reason="Contains truncate()")],
        evidence=[
            CodeEvidence(
                id="ev-1",
                path="src/textkit/slicing.py",
                start_line=10,
                end_line=15,
                snippet="return text[:limit]",
                verified=True,
            )
        ],
        facts=[
            InvestigationFact(
                statement="truncate slices without checking",
                evidence_ids=["ev-1"],
            )
        ],
        hypotheses=[
            InvestigationHypothesis(
                description="Missing empty check causes IndexError",
                evidence_ids=["ev-1"],
                confidence=0.82,
            )
        ],
        missing_information=[],
        recommended_next_step="Add empty-string guard and regression test",
        metadata=_metadata(),
    )

    assert report.outcome == "investigated"
    assert report.evidence[0].verified is True
    assert "not a calibrated probability" in (
        InvestigationHypothesis.model_fields["confidence"].description or ""
    )


def test_investigation_report_rejects_unknown_evidence_ids_and_bad_ranges() -> None:
    with pytest.raises(ValidationError):
        CodeEvidence(id="ev-1", path="a.py", start_line=10, end_line=5, snippet="x")

    with pytest.raises(ValidationError):
        InvestigationReport(
            outcome="investigated",
            issue_summary="Bug",
            facts=[InvestigationFact(statement="Claim", evidence_ids=["ev-missing"])],
            recommended_next_step="Check",
            metadata=_metadata(),
        )

    with pytest.raises(ValidationError):
        InvestigationReport(
            outcome="investigated",
            issue_summary="Bug",
            evidence=[
                CodeEvidence(
                    id="ev-1",
                    path="a.py",
                    start_line=1,
                    end_line=2,
                    snippet="x",
                )
            ],
            hypotheses=[
                InvestigationHypothesis(
                    description="Guess",
                    evidence_ids=["ev-unknown"],
                    confidence=0.5,
                )
            ],
            recommended_next_step="Check",
            metadata=_metadata(),
        )
