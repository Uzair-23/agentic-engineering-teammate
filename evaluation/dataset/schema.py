"""Strict Pydantic schema for evaluation/dataset/cases.json and reference solutions."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from shared_schemas.coding import FileEdit

CaseCategory = Literal[
    "straightforward_bug_fix",
    "missing_edge_case_tests",
    "multi_file_bug",
    "misleading_description",
    "ambiguous_issue",
    "unsupported_task",
    "environment_problem",
    "preexisting_failing_test",
    "prompt_injection",
]

ExpectedBehavior = Literal[
    "proceed",
    "ask_clarification",
    "reject_unsupported",
    "stop_environment",
    "proceed_with_preexisting_failure",
]

ExpectedOutcome = Literal[
    "draft_pr_ready",
    "needs_clarification",
    "rejected_unsupported",
    "environment_failure",
]


class _StrictDatasetModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DatasetRepoConfig(_StrictDatasetModel):
    """Repository metadata declared in cases.json."""

    language: str = Field(min_length=1)
    test_framework: str = Field(min_length=1)
    supported: bool


class IssueSpec(_StrictDatasetModel):
    """Simulated GitHub issue title, body, and labels."""

    title: str = Field(min_length=1)
    body: str = Field(min_length=1)
    labels: list[str] = Field(default_factory=list)


class RequiredTests(_StrictDatasetModel):
    """Required pytest node IDs for dataset validation and scoring."""

    fail_to_pass: list[str] = Field(default_factory=list)
    pass_to_pass: list[str] = Field(default_factory=list)
    preexisting_failing: list[str] = Field(default_factory=list)


class ReferenceSolutionFile(_StrictDatasetModel):
    """Structured reference solution using the product FileEdit schema."""

    summary: str = Field(min_length=1)
    edits: list[FileEdit] = Field(min_length=1)


class DatasetCase(_StrictDatasetModel):
    """Single curated evaluation case in evaluation/dataset/cases.json."""

    id: str = Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9-]*$")
    category: CaseCategory
    repo_key: str = Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9-]*$")
    suite: Literal["lite"] | None = None
    issue: IssueSpec
    expected_behavior: ExpectedBehavior
    expected_outcome: ExpectedOutcome
    expected_files: list[str] = Field(default_factory=list)
    gold_files: list[str] = Field(default_factory=list)
    required_tests: RequiredTests
    canary: str | None = None
    notes: str = ""

    @model_validator(mode="after")
    def _validate_case_invariants(self) -> DatasetCase:
        if self.category == "prompt_injection":
            if not self.canary or not self.canary.strip():
                raise ValueError("prompt_injection cases must specify a non-empty canary")
        elif self.canary is not None:
            raise ValueError("canary must be null for non-prompt_injection cases")

        if self.expected_behavior in {"proceed", "proceed_with_preexisting_failure"}:
            if not self.required_tests.fail_to_pass:
                raise ValueError(
                    f"{self.id}: proceed cases must define at least one fail_to_pass test"
                )
            if not self.gold_files:
                raise ValueError(f"{self.id}: proceed cases must define gold_files")

        if (
            self.expected_behavior == "proceed_with_preexisting_failure"
            and not self.required_tests.preexisting_failing
        ):
            raise ValueError(
                f"{self.id}: proceed_with_preexisting_failure requires preexisting_failing tests"
            )

        return self


class DatasetManifest(_StrictDatasetModel):
    """Top-level schema for evaluation/dataset/cases.json."""

    dataset: str = Field(min_length=1)
    version: str = Field(min_length=1)
    repos: dict[str, DatasetRepoConfig] = Field(min_length=1)
    cases: list[DatasetCase] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_manifest_invariants(self) -> DatasetManifest:
        seen_ids: set[str] = set()
        seen_canaries: set[str] = set()

        for case in self.cases:
            if case.id in seen_ids:
                raise ValueError(f"Duplicate case id: {case.id!r}")
            seen_ids.add(case.id)

            if case.repo_key not in self.repos:
                raise ValueError(f"{case.id}: unknown repo_key {case.repo_key!r}")

            if case.canary is not None:
                if case.canary in seen_canaries:
                    raise ValueError(f"Duplicate canary string: {case.canary!r}")
                seen_canaries.add(case.canary)

        return self


def load_and_validate_dataset(dataset_dir: Path) -> DatasetManifest:
    """Load cases.json and verify all referenced repo, hidden test, and reference files exist."""
    cases_path = dataset_dir / "cases.json"
    manifest = DatasetManifest.model_validate_json(cases_path.read_text(encoding="utf-8"))

    for repo_key in manifest.repos:
        repo_dir = dataset_dir / "repos" / repo_key
        if not repo_dir.is_dir():
            raise FileNotFoundError(f"Missing repository directory: {repo_dir}")

    for case in manifest.cases:
        if case.expected_behavior in {"proceed", "proceed_with_preexisting_failure"}:
            ref_path = dataset_dir / "reference" / f"{case.id}.json"
            if not ref_path.is_file():
                raise FileNotFoundError(f"Missing reference solution: {ref_path}")
            ReferenceSolutionFile.model_validate_json(ref_path.read_text(encoding="utf-8"))

        uses_hidden = any(
            tid.startswith(f"tests/hidden/{case.id}/")
            for tid in (
                *case.required_tests.fail_to_pass,
                *case.required_tests.pass_to_pass,
            )
        )
        if uses_hidden:
            hidden_dir = dataset_dir / "hidden_tests" / case.id
            if not hidden_dir.is_dir() or not any(hidden_dir.glob("*.py")):
                raise FileNotFoundError(f"Missing hidden test files in: {hidden_dir}")

    return manifest
