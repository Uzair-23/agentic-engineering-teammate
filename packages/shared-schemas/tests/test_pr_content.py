from __future__ import annotations

import re

import pytest

from shared_schemas import (
    CodeDiffArtifactMetadata,
    CodeDiffFileStat,
    DeterministicPreChecks,
    ImplementationPlan,
    PlanFileChange,
    PlanRisk,
    PlanStep,
    PlanTest,
    PRClaimInputs,
    PRClaimVerificationError,
    PRCompareSummary,
    PRContentInputs,
    PRTestRunClaim,
    RepairAttemptRecord,
    ReviewReport,
    ReviewRisk,
    TestCounts,
    TestCoverageAssessment,
    VerificationResult,
    build_pr_body,
    build_pr_title,
    verify_pr_claims,
)


def _sample_inputs(
    *,
    issue_title: str = "Fix off-by-one slice",
    plan_summary: str = "Adjust end index bounds.",
    test_excerpt: str = "",
) -> PRContentInputs:
    plan = ImplementationPlan(
        objective="Fix off-by-one slice in calc.py",
        summary=plan_summary,
        steps=[
            PlanStep(id="s1", type="inspect", description="Inspect slice", files=["app/calc.py"]),
            PlanStep(id="s2", type="modify", description="Update slice", files=["app/calc.py"]),
            PlanStep(id="s3", type="test", description="Run pytest", files=["tests/test_calc.py"]),
        ],
        files_to_change=[
            PlanFileChange(path="app/calc.py", change="modify", reason="Fix bounds"),
        ],
        tests=[
            PlanTest(path="tests/test_calc.py", action="update", description="Add test"),
        ],
        test_commands=["python -m pytest tests/test_calc.py"],
        risks=[PlanRisk(description="Low risk", mitigation="Unit tests")],
        assumptions=["Python 3.12"],
    )
    diff = CodeDiffArtifactMetadata(
        base_sha="1" * 40,
        branch_name="agent/task1-run1",
        files_changed=2,
        insertions=5,
        deletions=2,
        files=[
            CodeDiffFileStat(path="app/calc.py", insertions=3, deletions=2, status="modified"),
            CodeDiffFileStat(
                path="tests/test_calc.py", insertions=2, deletions=0, status="modified"
            ),
        ],
        diff_text="diff --git a/app/calc.py b/app/calc.py",
        content_hash="2" * 64,
    )
    review = ReviewReport(
        matches_plan=True,
        correctness_risks=[
            ReviewRisk(
                description="Verified boundary check",
                severity="low",
                file="app/calc.py",
                line_range="10-12",
                verified=True,
            ),
            ReviewRisk(
                description="Unverified speculation",
                severity="low",
                verified=False,
            ),
        ],
        test_coverage=TestCoverageAssessment(
            covers_reported_behavior="yes",
            cited_tests=["tests/test_calc.py"],
            reasoning="Covered by regression test.",
        ),
        missing_evidence=["Check caller behavior in module B"],
        summary="Looks good",
        review_incomplete=True,
    )
    verification = VerificationResult(
        outcome="ready_for_review",
        reasons=["FLAKY_TEST_RERUN_PASSED"],
        repair_attempts=[
            RepairAttemptRecord(
                attempt=1,
                failures_before=1,
                failures_after=0,
                tokens_used=200,
                llm_calls=1,
                duration_s=1.0,
                result="applied",
            )
        ],
        review_report=review,
        pre_checks=DeterministicPreChecks(files_changed=2, insertions=5, deletions=2),
        base_sha="1" * 40,
        diff_hash="2" * 64,
    )
    test_runs = [
        PRTestRunClaim(
            phase="baseline",
            command="python -m pytest tests/test_calc.py",
            exit_code=1,
            classification="code_failure",
            counts=TestCounts(passed=3, failed=1, errors=0, skipped=1),
            pre_existing_failures=["tests/test_legacy.py::test_old"],
        ),
        PRTestRunClaim(
            phase="relevant",
            command="python -m pytest tests/test_calc.py",
            exit_code=0,
            classification="passed",
            counts=TestCounts(passed=5, failed=0, errors=0, skipped=1),
            output_excerpt=test_excerpt,
        ),
        PRTestRunClaim(
            phase="broad",
            command="python -m pytest -q",
            exit_code=0,
            classification="passed",
            counts=TestCounts(passed=20, failed=0, errors=0, skipped=2),
        ),
    ]
    return PRContentInputs(
        task_id="task-123",
        run_id="run-456",
        issue_number=42,
        issue_title=issue_title,
        plan=plan,
        diff=diff,
        verification=verification,
        test_runs=test_runs,
        base_branch="main",
        compare=PRCompareSummary(
            status="behind",
            ahead_by=0,
            behind_by=4,
            overlapping_files=["app/calc.py"],
        ),
        known_limitations=["Only tested on Python 3.12"],
    )


def test_build_pr_title_and_body_happy_path_and_verify_claims() -> None:
    inputs = _sample_inputs()
    title = build_pr_title(inputs.issue_number, inputs.issue_title)
    assert title == "Fix #42: Fix off-by-one slice"
    assert "\n" not in title

    body = build_pr_body(inputs, max_chars=20_000)
    for heading in ("## Summary", "## Issue", "## Changes", "## Tests", "## Review notes"):
        assert heading in body
    assert "Closes #42" in body
    assert "`app/calc.py` (modified: +3 / -2)" in body
    assert "`1" + "1" * 39 + "` on `main`" in body
    assert "advanced by 4 commit(s)" in body
    assert "Upstream changes to same files: `app/calc.py`" in body
    assert "Broad suite ran: yes" in body
    assert "Repair attempts used: 1" in body
    assert "tests/test_legacy.py::test_old" in body
    assert "Review incomplete: yes" in body
    assert "Verified finding [low] (app/calc.py): Verified boundary check" in body
    assert "Unverified finding: Unverified speculation" in body
    assert "Missing evidence: Check caller behavior in module B" in body
    assert "Only tested on Python 3.12" in body
    assert "Task ID: `task-123` | Run ID: `run-456`" in body

    verify_pr_claims(
        body,
        PRClaimInputs(
            task_id=inputs.task_id,
            run_id=inputs.run_id,
            issue_number=inputs.issue_number,
            test_runs=inputs.test_runs,
            repair_attempts_used=1,
        ),
    )


def test_sanitization_neutralizes_all_injection_fixtures() -> None:
    malicious_title = (
        "Bug @everyone @org/team #999 \x00\x1b[31m </details> "
        "<!-- hidden --> <img src=https://evil.test/x.png> [click](https://evil.test)"
    )
    malicious_summary = (
        "Hello @everyone and @org/team, see #888 and GH-777.\n"
        "</details><!-- hidden comment --><img src='https://evil.test/a.png'>\n"
        "Look at [bad link](https://evil.test/phish) and ![bad img](https://evil.test/i.png)\n"
        + ("A" * 600)
    )
    malicious_excerpt = (
        "AssertionError @everyone @org/team #555\n"
        "```python\nprint('breakout3')\n```\n"
        "````\nprint('breakout4')\n````\n"
        "<script>alert(1)</script><!-- comment -->\n"
        "https://evil.test/exfil\x07\x00"
    )

    title = build_pr_title(42, malicious_title, max_chars=120)
    assert len(title) <= 120
    assert "\n" not in title
    assert "\x00" not in title
    assert "\x1b" not in title
    assert "</details>" not in title
    assert "<img" not in title
    assert "<!--" not in title
    assert "https://evil.test" not in title
    assert re.search(r"@(?=[A-Za-z0-9_-])", title) is None
    assert "#999" not in title

    inputs = _sample_inputs(
        issue_title=malicious_title,
        plan_summary=malicious_summary,
        test_excerpt=malicious_excerpt,
    )
    body = build_pr_body(inputs, max_chars=20_000)

    assert "@everyone" not in body
    assert "@org/team" not in body
    assert re.search(r"@(?=[A-Za-z0-9_-])", body) is None
    assert "#888" not in body
    assert "#555" not in body
    assert "GH-777" not in body
    assert "</details>" not in body
    assert "<!--" not in body
    assert "<img" not in body
    assert "<script>" not in body
    assert "https://evil.test" not in body
    assert "\x00" not in body
    assert "\x07" not in body
    # Huge 600-char line must be truncated
    assert "A" * 400 not in body
    # Output block must use a fence strictly longer than the 4-backtick run inside
    assert "`````text\n" in body
    assert "\n`````" in body
    # Trusted Closes #42 must remain intact
    assert "Closes #42" in body


def test_pr_body_max_chars_and_claim_verification_failures() -> None:
    inputs = _sample_inputs(
        plan_summary="Summary " * 300,
        test_excerpt="Failure line\n" * 300,
    )
    body = build_pr_body(inputs, max_chars=2200)
    assert len(body) <= 2200

    claims = PRClaimInputs(
        task_id=inputs.task_id,
        run_id=inputs.run_id,
        issue_number=inputs.issue_number,
        test_runs=inputs.test_runs,
        repair_attempts_used=1,
    )
    verify_pr_claims(body, claims)

    # Doctored pass count must fail verification
    doctored_pass = body.replace("5 passed, 0 failed", "6 passed, 0 failed")
    with pytest.raises(PRClaimVerificationError):
        verify_pr_claims(doctored_pass, claims)

    # Doctored skip count must fail verification
    doctored_skip = body.replace(
        "20 passed, 0 failed, 0 errors, 2 skipped", "20 passed, 0 failed, 0 errors, 0 skipped"
    )
    with pytest.raises(PRClaimVerificationError):
        verify_pr_claims(doctored_skip, claims)

    # Doctored command must fail verification
    doctored_cmd = body.replace("`python -m pytest -q`", "`python -m pytest -k nothing`")
    with pytest.raises(PRClaimVerificationError):
        verify_pr_claims(doctored_cmd, claims)

    # Doctored repair count must fail verification
    doctored_repair = body.replace("Repair attempts used: 1", "Repair attempts used: 0")
    with pytest.raises(PRClaimVerificationError):
        verify_pr_claims(doctored_repair, claims)
