"""Fixed-template pytest command builder and JUnit XML / text output parser."""

from __future__ import annotations

import re
import shlex
import xml.etree.ElementTree as ET
from typing import Literal

from shared_schemas.command_policy import CommandPolicyError, ensure_allowed_command
from shared_schemas.testing import TestCounts, TestFailure

from runner.exceptions import SandboxCommandPolicyError, SandboxValidationError
from runner.schemas import TestRunnerMode

JUNIT_XML_FIXED_PATH = "/tmp/pytest-junit.xml"
_MAX_FAILURES_RETURNED = 25
_MAX_EXCERPT_CHARS = 800

_SUMMARY_ITEM_RE = re.compile(
    r"(\d+)\s+(passed|failed|errors?|skipped|xfailed|xpassed)",
    re.IGNORECASE,
)
_FAILED_LINE_RE = re.compile(r"^(FAILED|ERROR)\s+([^\s]+)(?:\s+-\s+(.*))?$")
_TRACEBACK_FRAME_RE = re.compile(
    r'(?:File\s+"([^"]+)",\s+line\s+(\d+)|([A-Za-z0-9_./-]+\.py):(\d+):)'
)


def _extract_repo_frames(text: str) -> list[str]:
    frames: list[str] = []
    seen: set[str] = set()
    for match in _TRACEBACK_FRAME_RE.finditer(text):
        path = match.group(1) or match.group(3) or ""
        line = match.group(2) or match.group(4) or ""
        if not path:
            continue
        if path.startswith(("/opt/", "/usr/", "/lib/")):
            continue
        normalized = path.removeprefix("/workspace/")
        frame = f"{normalized}:{line}" if line else normalized
        if frame not in seen:
            seen.add(frame)
            frames.append(frame)
            if len(frames) >= 10:
                break
    return frames


def _truncate_excerpt(text: str, max_chars: int = _MAX_EXCERPT_CHARS) -> str:
    stripped = text.strip()
    if len(stripped) <= max_chars:
        return stripped
    return stripped[: max_chars - 3] + "..."


def build_pytest_argv(
    *,
    scope: list[str] | Literal["all"],
    mode: TestRunnerMode,
    test_ids: list[str] | None = None,
) -> tuple[list[str], str]:
    """Build a strict, fixed-template pytest argv and display command string.

    Validates all caller-supplied paths and test_ids against shared_schemas.command_policy.
    Never accepts free-form flags or shell strings.
    """
    targets: list[str] = []
    if mode == "rerun_failed":
        if not test_ids:
            raise SandboxValidationError("test_ids is required when mode is 'rerun_failed'")
        targets = [tid.strip() for tid in test_ids if tid.strip()]
        if not targets:
            raise SandboxValidationError("test_ids must contain at least one non-empty test ID")
    else:
        if isinstance(scope, list):
            targets = [p.strip() for p in scope if p.strip()]
            if not targets:
                raise SandboxValidationError("scope list must contain at least one non-empty path")
        if test_ids:
            extra_ids = [tid.strip() for tid in test_ids if tid.strip()]
            targets.extend(extra_ids)

    # Validate targets via shared command_policy using a canonical pytest command.
    policy_cmd = " ".join(["pytest", "-q", *(shlex.quote(t) for t in targets)])
    try:
        validation = ensure_allowed_command(policy_cmd)
    except CommandPolicyError as exc:
        raise SandboxCommandPolicyError(str(exc)) from exc

    # Reconstruct validated target tokens (everything after 'pytest' and '-q').
    validated_targets = list(validation.argv[2:])

    argv = [
        "python",
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        f"--junitxml={JUNIT_XML_FIXED_PATH}",
        *validated_targets,
    ]
    display_cmd = " ".join(shlex.quote(part) for part in argv)
    return argv, display_cmd


def parse_junit_xml(
    raw_xml: str,
    *,
    max_failures: int = _MAX_FAILURES_RETURNED,
    max_excerpt_chars: int = _MAX_EXCERPT_CHARS,
) -> tuple[TestCounts, list[TestFailure], int]:
    """Parse pytest JUnit XML output into TestCounts and bounded TestFailure records."""
    stripped = raw_xml.strip()
    if not stripped:
        raise ValueError("Empty JUnit XML")
    upper_head = stripped[:512].upper()
    if "<!DOCTYPE" in upper_head or "<!ENTITY" in upper_head:
        raise ValueError("XML DOCTYPE/ENTITY declarations are forbidden")

    root = ET.fromstring(stripped)
    suites = list(root.findall("testsuite")) if root.tag == "testsuites" else [root]

    total = 0
    failed = 0
    errors = 0
    skipped = 0
    all_failures: list[TestFailure] = []

    for suite in suites:
        total += int(suite.attrib.get("tests", "0") or 0)
        failed += int(suite.attrib.get("failures", "0") or 0)
        errors += int(suite.attrib.get("errors", "0") or 0)
        skipped += int(suite.attrib.get("skipped", "0") or 0)

        for tc in suite.findall("testcase"):
            failure_el = tc.find("failure")
            error_el = tc.find("error")
            issue_el = failure_el if failure_el is not None else error_el
            if issue_el is None:
                continue

            classname = tc.attrib.get("classname", "").strip()
            name = tc.attrib.get("name", "").strip()
            file_attr = tc.attrib.get("file")
            line_attr = tc.attrib.get("line")
            line_num = (
                int(line_attr)
                if line_attr and line_attr.isdigit() and int(line_attr) >= 1
                else None
            )

            if file_attr and name:
                test_id = f"{file_attr}::{name}"
            elif classname and name:
                test_id = f"{classname}::{name}"
            else:
                test_id = name or classname or "unknown_test"

            message = (issue_el.attrib.get("message") or "").strip()
            body = (issue_el.text or "").strip()
            if not message and body:
                message = body.splitlines()[-1].strip()
            excerpt = _truncate_excerpt(body or message, max_excerpt_chars)
            repo_frames = _extract_repo_frames(body)

            if file_attr is None and repo_frames:
                first_path, _, first_line = repo_frames[0].partition(":")
                file_attr = first_path
                if line_num is None and first_line.isdigit() and int(first_line) >= 1:
                    line_num = int(first_line)

            all_failures.append(
                TestFailure(
                    test_id=test_id,
                    file=file_attr,
                    line=line_num,
                    message=message[:500],
                    excerpt=excerpt,
                    repo_frames=repo_frames,
                )
            )

    passed = max(0, total - failed - errors - skipped)
    counts = TestCounts(passed=passed, failed=failed, errors=errors, skipped=skipped)
    truncated_count = max(0, len(all_failures) - max_failures)
    return counts, all_failures[:max_failures], truncated_count


def parse_pytest_text_fallback(
    stdout: str,
    stderr: str,
    *,
    max_failures: int = _MAX_FAILURES_RETURNED,
    max_excerpt_chars: int = _MAX_EXCERPT_CHARS,
) -> tuple[TestCounts, list[TestFailure], int]:
    """Deterministic fallback parser when JUnit XML is missing or unreadable."""
    combined = f"{stdout}\n{stderr}".strip()
    passed = 0
    failed = 0
    errors = 0
    skipped = 0

    for line in reversed(combined.splitlines()):
        matches = _SUMMARY_ITEM_RE.findall(line)
        if matches:
            for count_str, kind in matches:
                val = int(count_str)
                k = kind.lower()
                if k == "passed":
                    passed = val
                elif k == "failed":
                    failed = val
                elif k.startswith("error"):
                    errors = val
                elif k == "skipped":
                    skipped = val
            break

    failures: list[TestFailure] = []
    seen_ids: set[str] = set()
    for line in combined.splitlines():
        m = _FAILED_LINE_RE.match(line.strip())
        if not m:
            continue
        test_id = m.group(2).strip()
        msg = (m.group(3) or "").strip()
        if test_id in seen_ids:
            continue
        seen_ids.add(test_id)
        file_part = (
            test_id.split("::", 1)[0] if "::" in test_id or test_id.endswith(".py") else None
        )
        failures.append(
            TestFailure(
                test_id=test_id,
                file=file_part,
                line=None,
                message=msg[:500] or f"Test {m.group(1).lower()}",
                excerpt=_truncate_excerpt(combined, max_excerpt_chars),
                repo_frames=_extract_repo_frames(combined),
            )
        )

    counts = TestCounts(passed=passed, failed=failed, errors=errors, skipped=skipped)
    truncated_count = max(0, len(failures) - max_failures)
    return counts, failures[:max_failures], truncated_count
