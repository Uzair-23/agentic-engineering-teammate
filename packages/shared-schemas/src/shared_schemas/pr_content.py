"""Pure, deterministic GitHub pull request content builder, sanitizer, and claim verifier."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from shared_schemas.coding import CodeDiffArtifactMetadata
from shared_schemas.plan import ImplementationPlan
from shared_schemas.review import VerificationResult
from shared_schemas.testing import TestClassification, TestCounts, TestPhase

_HTML_COMMENT_RE = re.compile(r"<!--.*?(-->|$)", re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_REF_LINK_DEF_RE = re.compile(r"^\s*\[[^\]]+\]:\s*\S+.*$", re.MULTILINE)
_URL_RE = re.compile(r"(?:https?://|ftp://|javascript:|data:)[^\s)>\]]+", re.IGNORECASE)
_MENTION_RE = re.compile(r"@(?=[A-Za-z0-9_-])")
_HASH_REF_RE = re.compile(r"#(?=\d+)")
_GH_REF_RE = re.compile(r"\b(GH)-(?=\d+)", re.IGNORECASE)
_BACKTICK_RUN_RE = re.compile(r"`+")
_CONTROL_SINGLE_LINE_RE = re.compile(r"[\x00-\x1f\x7f]+")
_CONTROL_MULTILINE_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_TEST_CLAIM_LINE_RE = re.compile(
    r"^- \[(?P<phase>[a-z_]+)\] `(?P<command>[^`]+)` — "
    r"exit (?P<exit_code>-?\d+) \((?P<classification>[a-z_]+)\): "
    r"(?P<passed>\d+) passed, (?P<failed>\d+) failed, "
    r"(?P<errors>\d+) errors, (?P<skipped>\d+) skipped$"
)
_REPAIR_COUNT_RE = re.compile(r"^- Repair attempts used: (?P<count>\d+)$", re.MULTILINE)
_BROAD_RAN_RE = re.compile(r"^- Broad suite ran: (?P<val>yes|no)$", re.MULTILINE)


class PRClaimVerificationError(ValueError):
    """Raised when generated PR body claims diverge from stored verification artifacts."""


class PRTestRunClaim(BaseModel):
    """Deterministic summary derived from a stored `test_run` artifact."""

    model_config = ConfigDict(extra="forbid")

    phase: TestPhase
    command: str = Field(min_length=1)
    exit_code: int
    classification: TestClassification
    counts: TestCounts = Field(default_factory=TestCounts)
    flaky: bool = False
    pre_existing_failures: list[str] = Field(default_factory=list)
    output_excerpt: str = ""


class PRCompareSummary(BaseModel):
    """Pre-publish default-branch comparison summary from GitHub."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["identical", "ahead", "behind", "diverged"]
    ahead_by: int = Field(default=0, ge=0)
    behind_by: int = Field(default=0, ge=0)
    overlapping_files: list[str] = Field(default_factory=list)


class PRContentInputs(BaseModel):
    """Verified stored artifacts and metadata used to build a PR title and body."""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    issue_number: int = Field(ge=1)
    issue_title: str = ""
    plan: ImplementationPlan
    diff: CodeDiffArtifactMetadata
    verification: VerificationResult
    test_runs: list[PRTestRunClaim] = Field(default_factory=list)
    base_branch: str = Field(default="main", min_length=1)
    compare: PRCompareSummary | None = None
    known_limitations: list[str] = Field(default_factory=list)


class PRClaimInputs(BaseModel):
    """Expected claim ground truth derived from stored DB artifacts."""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    issue_number: int = Field(ge=1)
    test_runs: list[PRTestRunClaim] = Field(default_factory=list)
    repair_attempts_used: int = Field(default=0, ge=0)


def _truncate_text(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return text[: max_chars - 3].rstrip() + "..."


def sanitize_untrusted_text(
    text: str,
    *,
    single_line: bool = False,
    max_line_chars: int = 300,
    max_chars: int | None = None,
) -> str:
    """Neutralize mentions, #-references, HTML, links, control chars, and huge lines."""
    if not text:
        return ""

    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    if single_line:
        cleaned = _CONTROL_SINGLE_LINE_RE.sub(" ", cleaned)
    else:
        cleaned = _CONTROL_MULTILINE_RE.sub("", cleaned)

    # Strip HTML comments and tags iteratively to defeat nested tag smuggling.
    for _ in range(3):
        prev = cleaned
        cleaned = _HTML_COMMENT_RE.sub(" ", cleaned)
        cleaned = _HTML_TAG_RE.sub(" ", cleaned)
        if cleaned == prev:
            break

    # Remove markdown image/link URLs and bare URLs so untrusted text cannot emit links.
    cleaned = _MD_IMAGE_RE.sub(lambda m: m.group(1) or "", cleaned)
    cleaned = _MD_LINK_RE.sub(lambda m: m.group(1), cleaned)
    cleaned = _REF_LINK_DEF_RE.sub("", cleaned)
    cleaned = _URL_RE.sub("[link-removed]", cleaned)

    # Neutralize @mentions, @org/team, #N, and GH-N cross-references.
    cleaned = _MENTION_RE.sub("@\u200b", cleaned)
    cleaned = _HASH_REF_RE.sub("#\u200b", cleaned)
    cleaned = _GH_REF_RE.sub(lambda m: f"{m.group(1)}-\u200b", cleaned)

    if single_line:
        collapsed = " ".join(cleaned.split())
        if max_chars is not None:
            return _truncate_text(collapsed, max_chars)
        return _truncate_text(collapsed, max_line_chars)

    bounded_lines: list[str] = []
    for line in cleaned.split("\n"):
        stripped_line = line.rstrip()
        if len(stripped_line) > max_line_chars:
            stripped_line = _truncate_text(stripped_line, max_line_chars)
        bounded_lines.append(stripped_line)

    result = "\n".join(bounded_lines).strip()
    if max_chars is not None:
        return _truncate_text(result, max_chars)
    return result


def fence_untrusted_block(
    text: str,
    *,
    language: str = "text",
    max_chars: int = 2000,
    max_line_chars: int = 300,
) -> str:
    """Wrap sanitized untrusted output in a backtick fence longer than any internal run."""
    sanitized = sanitize_untrusted_text(
        text,
        single_line=False,
        max_line_chars=max_line_chars,
        max_chars=max_chars,
    )
    if not sanitized:
        sanitized = "(no output)"
    longest_run = max((len(m.group(0)) for m in _BACKTICK_RUN_RE.finditer(sanitized)), default=0)
    fence = "`" * max(3, longest_run + 1)
    return f"{fence}{language}\n{sanitized}\n{fence}"


def build_pr_title(
    issue_number: int,
    issue_title: str | None,
    *,
    max_chars: int = 200,
) -> str:
    """Build deterministic single-line PR title `Fix #N: <sanitized issue title>`."""
    prefix = f"Fix #{issue_number}: "
    raw_title = (issue_title or "").strip() or f"Issue {issue_number}"
    available = max(16, max_chars - len(prefix))
    safe_title = sanitize_untrusted_text(
        raw_title,
        single_line=True,
        max_line_chars=available,
        max_chars=available,
    )
    if not safe_title:
        safe_title = f"Issue {issue_number}"
    return _truncate_text(f"{prefix}{safe_title}", max_chars)


def _format_test_claim_line(run: PRTestRunClaim) -> str:
    safe_cmd = sanitize_untrusted_text(run.command, single_line=True, max_line_chars=240)
    safe_cmd = safe_cmd.replace("`", "'")
    return (
        f"- [{run.phase}] `{safe_cmd}` — exit {run.exit_code} ({run.classification}): "
        f"{run.counts.passed} passed, {run.counts.failed} failed, "
        f"{run.counts.errors} errors, {run.counts.skipped} skipped"
    )


def _render_pr_body(
    inputs: PRContentInputs,
    *,
    excerpt_max_chars: int,
    summary_max_chars: int,
    include_excerpts: bool,
) -> str:
    plan_obj = sanitize_untrusted_text(
        inputs.plan.objective, single_line=True, max_line_chars=300, max_chars=400
    )
    plan_sum = sanitize_untrusted_text(
        inputs.plan.summary, single_line=False, max_line_chars=300, max_chars=summary_max_chars
    )

    summary_lines = [
        "## Summary",
        f"- Objective: {plan_obj}",
        f"- Plan summary: {plan_sum}",
    ]

    issue_lines = [
        "## Issue",
        f"Closes #{inputs.issue_number}",
    ]

    changes_lines = [
        "## Changes",
        f"- Base commit: `{inputs.diff.base_sha}` on `{inputs.base_branch}`",
    ]
    if inputs.compare is not None:
        if inputs.compare.behind_by > 0:
            changes_lines.append(
                f"- Default branch status: `{inputs.base_branch}` has advanced by "
                f"{inputs.compare.behind_by} commit(s) since base commit"
            )
        else:
            changes_lines.append(
                f"- Default branch status: `{inputs.base_branch}` "
                "has not advanced since base commit"
            )
        if inputs.compare.overlapping_files:
            overlap = ", ".join(
                f"`{sanitize_untrusted_text(p, single_line=True, max_line_chars=160)}`"
                for p in inputs.compare.overlapping_files[:20]
            )
            changes_lines.append(f"- Upstream changes to same files: {overlap}")
    changes_lines.append(
        f"- Total diff: {inputs.diff.files_changed} file(s), "
        f"+{inputs.diff.insertions} / -{inputs.diff.deletions}"
    )
    for fstat in inputs.diff.files:
        safe_path = sanitize_untrusted_text(fstat.path, single_line=True, max_line_chars=200)
        changes_lines.append(
            f"- `{safe_path}` ({fstat.status}: +{fstat.insertions} / -{fstat.deletions})"
        )

    broad_ran = any(tr.phase == "broad" for tr in inputs.test_runs)
    repair_count = len(inputs.verification.repair_attempts)
    tests_lines = [
        "## Tests",
        f"- Broad suite ran: {'yes' if broad_ran else 'no'}",
        f"- Repair attempts used: {repair_count}",
    ]
    if not inputs.test_runs:
        tests_lines.append("- No test_run artifacts recorded.")
    else:
        for tr in inputs.test_runs:
            tests_lines.append(_format_test_claim_line(tr))

    pre_existing: list[str] = []
    for tr in inputs.test_runs:
        for item in tr.pre_existing_failures:
            safe_item = sanitize_untrusted_text(item, single_line=True, max_line_chars=200)
            if safe_item and safe_item not in pre_existing:
                pre_existing.append(safe_item)
    if pre_existing:
        tests_lines.append("- Baseline / pre-existing failures: " + ", ".join(pre_existing[:10]))
    else:
        tests_lines.append("- Baseline / pre-existing failures: none")

    if include_excerpts:
        for tr in inputs.test_runs:
            if tr.output_excerpt.strip():
                tests_lines.append(f"- Output excerpt ({tr.phase}):")
                tests_lines.append(
                    fence_untrusted_block(
                        tr.output_excerpt,
                        language="text",
                        max_chars=excerpt_max_chars,
                    )
                )

    review_lines = ["## Review notes"]
    report = inputs.verification.review_report
    if report is None:
        review_lines.append("- Review incomplete: yes (no verified review report recorded)")
    else:
        review_lines.append(f"- Review incomplete: {'yes' if report.review_incomplete else 'no'}")
        review_lines.append(f"- Matches approved plan: {'yes' if report.matches_plan else 'no'}")
        review_lines.append(
            f"- Test coverage assessment: {report.test_coverage.covers_reported_behavior}"
        )
        verified_findings = [
            r for r in (*report.correctness_risks, *report.security_risks) if r.verified
        ]
        unverified_findings = [
            r for r in (*report.correctness_risks, *report.security_risks) if not r.verified
        ]
        if verified_findings:
            for r in verified_findings[:10]:
                loc = f" ({r.file})" if r.file else ""
                desc = sanitize_untrusted_text(r.description, single_line=True, max_line_chars=240)
                review_lines.append(f"- Verified finding [{r.severity}]{loc}: {desc}")
        else:
            review_lines.append("- Verified review findings: none")

        if unverified_findings or report.missing_evidence:
            for r in unverified_findings[:5]:
                desc = sanitize_untrusted_text(r.description, single_line=True, max_line_chars=200)
                review_lines.append(f"- Unverified finding: {desc}")
            for ev in report.missing_evidence[:5]:
                safe_ev = sanitize_untrusted_text(ev, single_line=True, max_line_chars=200)
                review_lines.append(f"- Missing evidence: {safe_ev}")
        else:
            review_lines.append("- Missing evidence / unverified findings: none")

    limitations: list[str] = []
    for reason in (*inputs.verification.reasons, *inputs.known_limitations):
        safe_lim = sanitize_untrusted_text(reason, single_line=True, max_line_chars=200)
        if safe_lim and safe_lim not in limitations:
            limitations.append(safe_lim)
    if limitations:
        review_lines.append("- Known limitations: " + "; ".join(limitations[:10]))
    else:
        review_lines.append("- Known limitations: none reported")

    footer_lines = [
        "---",
        f"Task ID: `{inputs.task_id}` | Run ID: `{inputs.run_id}`",
    ]

    sections = [
        "\n".join(summary_lines),
        "\n".join(issue_lines),
        "\n".join(changes_lines),
        "\n".join(tests_lines),
        "\n".join(review_lines),
        "\n".join(footer_lines),
    ]
    return "\n\n".join(sections)


def build_pr_body(
    inputs: PRContentInputs,
    *,
    max_chars: int = 20000,
) -> str:
    """Build deterministic PR body from verified artifacts within `max_chars`."""
    if max_chars < 1:
        raise ValueError("max_chars must be >= 1")

    for include_excerpts, excerpt_max, summary_max in (
        (True, 1500, 1500),
        (True, 400, 800),
        (False, 0, 500),
        (False, 0, 200),
    ):
        body = _render_pr_body(
            inputs,
            excerpt_max_chars=excerpt_max,
            summary_max_chars=summary_max,
            include_excerpts=include_excerpts,
        )
        if len(body) <= max_chars:
            return body

    return _truncate_text(body, max_chars)


def verify_pr_claims(body: str, artifacts: PRClaimInputs) -> None:
    """Re-derive every test command, count, repair count, and ID in `body` from artifacts."""
    expected_close = f"Closes #{artifacts.issue_number}"
    if expected_close not in body:
        raise PRClaimVerificationError(f"PR body missing issue link {expected_close!r}")

    expected_footer = f"Task ID: `{artifacts.task_id}` | Run ID: `{artifacts.run_id}`"
    if expected_footer not in body:
        raise PRClaimVerificationError("PR body missing Task ID / Run ID footer")

    repair_match = _REPAIR_COUNT_RE.search(body)
    if repair_match is None:
        raise PRClaimVerificationError("PR body missing repair attempts count")
    if int(repair_match.group("count")) != artifacts.repair_attempts_used:
        raise PRClaimVerificationError(
            f"Repair attempts count mismatch: body={repair_match.group('count')}, "
            f"artifacts={artifacts.repair_attempts_used}"
        )

    broad_match = _BROAD_RAN_RE.search(body)
    if broad_match is None:
        raise PRClaimVerificationError("PR body missing broad suite ran indicator")
    expected_broad = "yes" if any(tr.phase == "broad" for tr in artifacts.test_runs) else "no"
    if broad_match.group("val") != expected_broad:
        raise PRClaimVerificationError(
            f"Broad suite ran mismatch: body={broad_match.group('val')!r}, "
            f"expected={expected_broad!r}"
        )

    parsed_claims: list[tuple[str, str, int, str, int, int, int, int]] = []
    for line in body.splitlines():
        m = _TEST_CLAIM_LINE_RE.match(line.strip())
        if m is not None:
            parsed_claims.append(
                (
                    m.group("phase"),
                    m.group("command"),
                    int(m.group("exit_code")),
                    m.group("classification"),
                    int(m.group("passed")),
                    int(m.group("failed")),
                    int(m.group("errors")),
                    int(m.group("skipped")),
                )
            )

    expected_claims = [
        (
            tr.phase,
            sanitize_untrusted_text(tr.command, single_line=True, max_line_chars=240).replace(
                "`", "'"
            ),
            tr.exit_code,
            tr.classification,
            tr.counts.passed,
            tr.counts.failed,
            tr.counts.errors,
            tr.counts.skipped,
        )
        for tr in artifacts.test_runs
    ]

    if parsed_claims != expected_claims:
        raise PRClaimVerificationError(
            f"PR body test claims do not match stored test_run artifacts: "
            f"body={parsed_claims!r}, expected={expected_claims!r}"
        )
