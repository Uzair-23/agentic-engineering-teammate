"""Static-only Python dependency parser (never executes setup.py or repo code)."""

from __future__ import annotations

import re
import tomllib
from pathlib import PurePosixPath

_OPTIONAL_GROUPS = frozenset({"test", "tests", "dev", "testing"})
_VALID_SPEC_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[A-Za-z0-9._,\s-]+\])?"
    r"(?:\s*(?:==|!=|>=|<=|>|<|~=)\s*[^;@\s]+(?:\s*,\s*(?:==|!=|>=|<=|>|<|~=)\s*[^;@\s]+)*)?"
    r"(?:\s*;\s*[A-Za-z0-9_.\s'\"=!<>\(\)andor]+)?$"
)
_UNSAFE_SPEC_SUBSTRINGS = ("http://", "https://", "file://", "git+", "hg+", "svn+", "bzr+", "@")


def is_requirement_file_path(rel_path: str) -> bool:
    """Return True if `rel_path` is pyproject.toml or requirements*.txt."""
    norm = rel_path.strip().lstrip("./")
    if not norm:
        return False
    p = PurePosixPath(norm)
    name = p.name.lower()
    if norm == "pyproject.toml":
        return True
    if name.startswith("requirements") and name.endswith(".txt"):
        return True
    return len(p.parts) >= 2 and p.parts[0].lower() == "requirements" and name.endswith(".txt")


def _sanitize_specifier(raw: str) -> str | None:
    # Strip inline comments
    no_comment = raw.split("#", 1)[0].strip()
    if not no_comment:
        return None
    if no_comment.startswith("-"):
        return None
    if no_comment in {".", ".."} or no_comment.startswith(("./", "../", "/")):
        return None
    lowered = no_comment.lower()
    if any(tok in lowered for tok in _UNSAFE_SPEC_SUBSTRINGS):
        return None
    if not _VALID_SPEC_RE.fullmatch(no_comment):
        return None
    return no_comment


def _parse_requirements_txt(content: str) -> list[str]:
    specs: list[str] = []
    buffer = ""
    for raw_line in content.splitlines():
        stripped = raw_line.rstrip()
        if stripped.endswith("\\"):
            buffer += stripped[:-1] + " "
            continue
        line = (buffer + stripped).strip()
        buffer = ""
        clean = _sanitize_specifier(line)
        if clean is not None:
            specs.append(clean)
    if buffer.strip():
        clean = _sanitize_specifier(buffer.strip())
        if clean is not None:
            specs.append(clean)
    return specs


def _parse_pyproject_toml(content: str) -> list[str]:
    try:
        data = tomllib.loads(content)
    except tomllib.TOMLDecodeError:
        return []
    if not isinstance(data, dict):
        return []

    project = data.get("project")
    if not isinstance(project, dict):
        return []

    raw_specs: list[str] = []
    deps = project.get("dependencies")
    if isinstance(deps, list):
        raw_specs.extend(str(item) for item in deps if isinstance(item, str))

    opt = project.get("optional-dependencies")
    if isinstance(opt, dict):
        for group, items in opt.items():
            if str(group).strip().lower() in _OPTIONAL_GROUPS and isinstance(items, list):
                raw_specs.extend(str(item) for item in items if isinstance(item, str))

    specs: list[str] = []
    for item in raw_specs:
        clean = _sanitize_specifier(item)
        if clean is not None:
            specs.append(clean)
    return specs


def parse_requirements_from_files(files: dict[str, str]) -> list[str]:
    """Parse third-party requirements statically from manifest files without executing code.

    Reads `pyproject.toml` ([project].dependencies and test/dev optional-dependencies)
    and `requirements*.txt`. Never executes `setup.py` or installs the project itself.
    """
    ordered: list[str] = []
    seen: set[str] = set()

    for rel_path in sorted(files.keys()):
        norm = rel_path.strip().lstrip("./")
        content = files[rel_path]
        if norm == "pyproject.toml":
            parsed = _parse_pyproject_toml(content)
        elif is_requirement_file_path(norm):
            parsed = _parse_requirements_txt(content)
        else:
            continue

        for spec in parsed:
            key = spec.lower()
            if key not in seen:
                seen.add(key)
                ordered.append(spec)

    return ordered
