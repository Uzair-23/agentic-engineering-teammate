from __future__ import annotations

import ast
import json
import os
import shutil
import stat
import subprocess
import time
import tomllib
from pathlib import Path, PurePosixPath
from typing import Any

from repo_tools.cache import RepositoryToolCache, resolve_commit_sha
from repo_tools.schemas import (
    CodeSearchMatch,
    FindSymbolsInput,
    FindSymbolsOutput,
    FindTestsForFileInput,
    FindTestsForFileOutput,
    GetRepositoryMetadataInput,
    ListRepositoryFilesInput,
    ListRepositoryFilesOutput,
    ReadFileInput,
    ReadFileOutput,
    RepositoryFileEntry,
    RepositoryMetadataOutput,
    SearchCodeInput,
    SearchCodeOutput,
    SymbolEntry,
    TestCandidate,
)
from repo_tools.security import (
    RIPGREP_EXCLUDE_GLOBS,
    PathTraversalError,
    SensitiveFileAccessError,
    ToolTimeoutError,
    is_binary_file,
    is_ignored_dir,
    is_sensitive_path,
    validate_repo_path,
)

_DEFAULT_CACHE = RepositoryToolCache()
_PYTEST_MARKERS = frozenset({"pytest.ini", ".pytest.ini", "conftest.py", "tox.ini", "setup.cfg"})
_ENTRY_FILENAMES = frozenset({"main.py", "app.py", "cli.py", "__main__.py", "wsgi.py", "asgi.py"})
_MAX_SNIPPET_LINE_CHARS = 400


def _check_deadline(deadline: float, tool_name: str) -> None:
    if time.monotonic() > deadline:
        raise ToolTimeoutError(f"{tool_name} exceeded timeout")


def _walk_repo_files(
    repo_root: Path,
    *,
    max_file_bytes: int,
    deadline: float,
    tool_name: str,
) -> list[RepositoryFileEntry]:
    resolved_root = repo_root.resolve()
    entries: list[RepositoryFileEntry] = []

    for current_root, dirnames, filenames in os.walk(resolved_root, followlinks=False):
        _check_deadline(deadline, tool_name)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not is_ignored_dir(d) and not (Path(current_root) / d).is_symlink()
        )
        root_path = Path(current_root)
        for filename in sorted(filenames):
            _check_deadline(deadline, tool_name)
            full_path = root_path / filename
            try:
                st = os.lstat(full_path)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                resolved_target = full_path.resolve()
                if not resolved_target.is_relative_to(resolved_root):
                    continue
                try:
                    st = os.stat(resolved_target)
                except OSError:
                    continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if st.st_size > max_file_bytes:
                continue

            rel_posix = full_path.relative_to(resolved_root).as_posix()
            if is_sensitive_path(rel_posix):
                continue
            if is_binary_file(full_path):
                continue
            entries.append(RepositoryFileEntry(path=rel_posix, size_bytes=st.st_size))

    return entries


def list_repository_files(
    params: ListRepositoryFilesInput,
    *,
    cache: RepositoryToolCache | None = None,
) -> ListRepositoryFilesOutput:
    """List bounded, non-sensitive, non-ignored files in a local repository checkout."""
    repo_root = Path(params.repo_path).resolve()
    if not repo_root.is_dir():
        raise FileNotFoundError(f"Repository directory does not exist: {params.repo_path!r}")

    active_cache = cache if cache is not None else _DEFAULT_CACHE
    commit_sha = resolve_commit_sha(repo_root)
    cached = active_cache.get(repo_root, commit_sha, "inventory")
    if isinstance(cached, list):
        truncated = len(cached) > params.max_files
        return ListRepositoryFilesOutput(
            files=cached[: params.max_files],
            total_scanned=len(cached),
            truncated=truncated,
            commit_sha=commit_sha,
            cache_hit=True,
        )

    deadline = time.monotonic() + params.timeout_seconds
    all_entries = _walk_repo_files(
        repo_root,
        max_file_bytes=params.max_file_bytes,
        deadline=deadline,
        tool_name="list_repository_files",
    )
    active_cache.set(repo_root, commit_sha, "inventory", all_entries)
    truncated = len(all_entries) > params.max_files
    return ListRepositoryFilesOutput(
        files=all_entries[: params.max_files],
        total_scanned=len(all_entries),
        truncated=truncated,
        commit_sha=commit_sha,
        cache_hit=False,
    )


def get_repository_metadata(
    params: GetRepositoryMetadataInput,
    *,
    cache: RepositoryToolCache | None = None,
) -> RepositoryMetadataOutput:
    """Detect language, package manager, test framework, entry points, and layout statically."""
    repo_root = Path(params.repo_path).resolve()
    if not repo_root.is_dir():
        raise FileNotFoundError(f"Repository directory does not exist: {params.repo_path!r}")

    active_cache = cache if cache is not None else _DEFAULT_CACHE
    commit_sha = resolve_commit_sha(repo_root)
    cached = active_cache.get(repo_root, commit_sha, "metadata")
    if isinstance(cached, RepositoryMetadataOutput):
        return cached.model_copy(update={"cache_hit": True})

    inventory = list_repository_files(
        ListRepositoryFilesInput(
            repo_path=str(repo_root),
            max_files=1000,
            timeout_seconds=params.timeout_seconds,
        ),
        cache=active_cache,
    )
    paths = [entry.path for entry in inventory.files]
    lower_basenames = {PurePosixPath(p).name.lower(): p for p in paths}
    has_py = any(p.endswith(".py") for p in paths)

    marker_files: list[str] = []
    for candidate in (
        "pyproject.toml",
        "uv.lock",
        "poetry.lock",
        "Pipfile",
        "Pipfile.lock",
        "requirements.txt",
        "requirements-dev.txt",
        "setup.py",
        "setup.cfg",
        "pytest.ini",
        ".pytest.ini",
        "conftest.py",
        "tox.ini",
        "package.json",
    ):
        if candidate.lower() in lower_basenames or any(
            PurePosixPath(p).name.lower() == candidate.lower() for p in paths
        ):
            marker_files.append(candidate)

    package_manager = "unknown"
    test_framework = "unknown"
    entry_points: list[str] = []

    pyproject_path = repo_root / "pyproject.toml"
    pyproject_data: dict[str, Any] = {}
    if pyproject_path.is_file() and not is_sensitive_path("pyproject.toml"):
        try:
            pyproject_data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            pyproject_data = {}

    if "uv.lock" in marker_files:
        package_manager = "uv"
    elif "poetry.lock" in marker_files or (
        isinstance(pyproject_data.get("tool"), dict) and "poetry" in pyproject_data["tool"]
    ):
        package_manager = "poetry"
    elif "Pipfile" in marker_files or "Pipfile.lock" in marker_files:
        package_manager = "pipenv"
    elif "pyproject.toml" in marker_files or any(
        PurePosixPath(p).name.lower().startswith("requirements") and p.endswith(".txt")
        for p in paths
    ):
        package_manager = "pip"
    elif "setup.py" in marker_files or "setup.cfg" in marker_files:
        package_manager = "setuptools"

    tool_section = pyproject_data.get("tool")
    if (
        (isinstance(tool_section, dict) and "pytest" in tool_section)
        or any(PurePosixPath(p).name.lower() in _PYTEST_MARKERS for p in paths)
        or any(
            PurePosixPath(p).parts[0] == "tests"
            and PurePosixPath(p).name.startswith("test_")
            and p.endswith(".py")
            for p in paths
            if PurePosixPath(p).parts
        )
    ):
        test_framework = "pytest"

    project_section = pyproject_data.get("project")
    if isinstance(project_section, dict):
        scripts = project_section.get("scripts")
        if isinstance(scripts, dict):
            for name, target in scripts.items():
                entry_points.append(f"{name}={target}")

    for rel_path in paths:
        if PurePosixPath(rel_path).name.lower() in _ENTRY_FILENAMES:
            entry_points.append(rel_path)

    top_dirs = sorted({PurePosixPath(p).parts[0] for p in paths if len(PurePosixPath(p).parts) > 1})
    python_packages = sorted(
        {
            PurePosixPath(p).parent.as_posix()
            for p in paths
            if PurePosixPath(p).name == "__init__.py"
        }
    )

    language = (
        "python"
        if (has_py or package_manager != "unknown" or test_framework == "pytest")
        else "unknown"
    )
    layout: dict[str, object] = {
        "src_layout": "src" in top_dirs,
        "tests_dir": "tests" in top_dirs,
        "top_level_dirs": top_dirs,
        "python_packages": python_packages[:50],
    }

    output = RepositoryMetadataOutput(
        language=language,
        package_manager=package_manager,
        test_framework=test_framework,
        entry_points=sorted(dict.fromkeys(entry_points))[:50],
        layout=layout,
        marker_files=sorted(set(marker_files)),
        commit_sha=commit_sha,
        cache_hit=False,
    )
    active_cache.set(repo_root, commit_sha, "metadata", output)
    return output


def read_file(params: ReadFileInput) -> ReadFileOutput:
    """Read a bounded line range from a path-validated, non-sensitive repository file."""
    repo_root = Path(params.repo_path).resolve()
    if not repo_root.is_dir():
        raise FileNotFoundError(f"Repository directory does not exist: {params.repo_path!r}")

    target_path, rel_posix = validate_repo_path(repo_root, params.relative_path)
    if not target_path.is_file():
        raise FileNotFoundError(f"File not found: {rel_posix!r}")
    if is_binary_file(target_path):
        raise ValueError(f"Refusing to read binary file: {rel_posix!r}")

    requested_end = (
        min(params.end_line, params.start_line + params.max_lines - 1)
        if params.end_line is not None
        else (params.start_line + params.max_lines - 1)
    )

    lines_collected: list[str] = []
    bytes_read = 0
    total_lines = 0
    truncated = False
    actual_end = params.start_line - 1

    with target_path.open("r", encoding="utf-8", errors="replace") as handle:
        for line_no, raw_line in enumerate(handle, start=1):
            total_lines = line_no
            if line_no < params.start_line:
                continue
            if line_no > requested_end:
                truncated = True
                continue
            line_bytes = len(raw_line.encode("utf-8", errors="replace"))
            if bytes_read + line_bytes > params.max_bytes and lines_collected:
                truncated = True
                continue
            if line_bytes > params.max_bytes and not lines_collected:
                encoded = raw_line.encode("utf-8", errors="replace")[: params.max_bytes]
                raw_line = encoded.decode("utf-8", errors="replace")
                line_bytes = len(encoded)
                truncated = True
            lines_collected.append(raw_line)
            bytes_read += line_bytes
            actual_end = line_no

    return ReadFileOutput(
        path=rel_posix,
        start_line=params.start_line,
        end_line=max(actual_end, 0),
        total_lines=total_lines,
        content="".join(lines_collected),
        bytes_read=bytes_read,
        truncated=truncated,
    )


def _build_ripgrep_command(params: SearchCodeInput, repo_root: Path) -> list[str]:
    rg_bin = shutil.which("rg")
    if rg_bin is None:
        raise FileNotFoundError("ripgrep ('rg') executable was not found on PATH")
    cmd = [
        rg_bin,
        "--json",
        "--no-follow",
        "--max-filesize",
        params.max_filesize,
        "--max-count",
        str(params.max_results),
    ]
    if params.fixed_strings:
        cmd.append("--fixed-strings")
    if not params.case_sensitive:
        cmd.append("--ignore-case")
    for glob_pattern in RIPGREP_EXCLUDE_GLOBS:
        cmd.extend(["--glob", glob_pattern])
    if params.glob:
        cmd.extend(["--glob", params.glob])
    cmd.extend(["--", params.query, str(repo_root)])
    return cmd


def _parse_ripgrep_json(
    stdout_text: str,
    *,
    repo_root: Path,
    max_results: int,
) -> tuple[list[CodeSearchMatch], bool]:
    matches: list[CodeSearchMatch] = []
    truncated = False
    for line in stdout_text.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") != "match":
            continue
        data = event.get("data") or {}
        path_text = (data.get("path") or {}).get("text")
        line_number = data.get("line_number")
        line_text = ((data.get("lines") or {}).get("text") or "").rstrip("\r\n")
        if not isinstance(path_text, str) or not isinstance(line_number, int):
            continue

        # Convert ripgrep path back to relative POSIX and enforce workspace/denylist safety.
        candidate = Path(path_text)
        try:
            rel_candidate = (
                candidate.relative_to(repo_root).as_posix()
                if candidate.is_absolute()
                else path_text
            )
            _, safe_rel = validate_repo_path(repo_root, rel_candidate)
        except (ValueError, PathTraversalError, SensitiveFileAccessError):
            continue

        if len(matches) >= max_results:
            truncated = True
            break
        matches.append(
            CodeSearchMatch(
                path=safe_rel,
                line_number=line_number,
                line_text=line_text[:_MAX_SNIPPET_LINE_CHARS],
            )
        )
    return matches, truncated


def search_code(params: SearchCodeInput) -> SearchCodeOutput:
    """Search repository code using ripgrep with file-size, result, and timeout caps."""
    repo_root = Path(params.repo_path).resolve()
    if not repo_root.is_dir():
        raise FileNotFoundError(f"Repository directory does not exist: {params.repo_path!r}")

    cmd = _build_ripgrep_command(params, repo_root)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        stdout_text, stderr_text = proc.communicate(timeout=params.timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        proc.communicate()
        raise ToolTimeoutError(
            f"search_code timed out after {params.timeout_seconds:.1f}s"
        ) from exc

    # ripgrep exits 0 on matches, 1 on no matches, 2 on error.
    if proc.returncode not in (0, 1):
        raise RuntimeError(
            f"ripgrep failed with exit code {proc.returncode}: {stderr_text.strip()[:200]}"
        )

    matches, truncated = _parse_ripgrep_json(
        stdout_text,
        repo_root=repo_root,
        max_results=params.max_results,
    )
    return SearchCodeOutput(
        query=params.query,
        matches=matches,
        total_matches=len(matches),
        truncated=truncated,
    )


def _extract_python_symbols(file_path: Path, rel_path: str) -> list[SymbolEntry]:
    try:
        source = file_path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source, filename=rel_path)
    except (OSError, SyntaxError, ValueError):
        return []

    symbols: list[SymbolEntry] = []

    def _visit(node: ast.AST, current_class: str | None = None) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                symbols.append(
                    SymbolEntry(
                        path=rel_path,
                        name=child.name,
                        kind="class",
                        line=child.lineno,
                        end_line=child.end_lineno or child.lineno,
                        parent=current_class,
                    )
                )
                _visit(child, current_class=child.name)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if current_class is not None:
                    kind: Any = "method"
                elif isinstance(child, ast.AsyncFunctionDef):
                    kind = "async_function"
                else:
                    kind = "function"
                symbols.append(
                    SymbolEntry(
                        path=rel_path,
                        name=child.name,
                        kind=kind,
                        line=child.lineno,
                        end_line=child.end_lineno or child.lineno,
                        parent=current_class,
                    )
                )
            elif isinstance(child, ast.Import):
                for alias in child.names:
                    symbols.append(
                        SymbolEntry(
                            path=rel_path,
                            name=alias.asname or alias.name,
                            kind="import",
                            line=child.lineno,
                            end_line=child.end_lineno or child.lineno,
                            module=alias.name,
                        )
                    )
            elif isinstance(child, ast.ImportFrom):
                prefix = "." * child.level
                mod = f"{prefix}{child.module or ''}"
                for alias in child.names:
                    symbols.append(
                        SymbolEntry(
                            path=rel_path,
                            name=alias.name,
                            kind="import_from",
                            line=child.lineno,
                            end_line=child.end_lineno or child.lineno,
                            module=mod,
                        )
                    )

    _visit(tree)
    return symbols


def find_symbols(
    params: FindSymbolsInput,
    *,
    cache: RepositoryToolCache | None = None,
) -> FindSymbolsOutput:
    """Build or query the AST-based Python symbol index (never imports or executes repo code)."""
    repo_root = Path(params.repo_path).resolve()
    if not repo_root.is_dir():
        raise FileNotFoundError(f"Repository directory does not exist: {params.repo_path!r}")

    if params.relative_path is not None:
        _, safe_rel_filter = validate_repo_path(repo_root, params.relative_path)
    else:
        safe_rel_filter = None

    active_cache = cache if cache is not None else _DEFAULT_CACHE
    commit_sha = resolve_commit_sha(repo_root)
    cached_index = active_cache.get(repo_root, commit_sha, "symbol_index")

    if isinstance(cached_index, list):
        all_symbols: list[SymbolEntry] = cached_index
        cache_hit = True
    else:
        cache_hit = False
        deadline = time.monotonic() + params.timeout_seconds
        inventory = list_repository_files(
            ListRepositoryFilesInput(
                repo_path=str(repo_root),
                max_files=1000,
                timeout_seconds=params.timeout_seconds,
            ),
            cache=active_cache,
        )
        all_symbols = []
        for entry in inventory.files:
            _check_deadline(deadline, "find_symbols")
            if not entry.path.endswith(".py"):
                continue
            target = repo_root / PurePosixPath(entry.path)
            all_symbols.extend(_extract_python_symbols(target, entry.path))
        active_cache.set(repo_root, commit_sha, "symbol_index", all_symbols)

    filtered = all_symbols
    if safe_rel_filter is not None:
        filtered = [sym for sym in filtered if sym.path == safe_rel_filter]
    if params.kind is not None:
        filtered = [sym for sym in filtered if sym.kind == params.kind]
    if params.query:
        needle = params.query.lower()
        filtered = [
            sym
            for sym in filtered
            if needle in sym.name.lower()
            or (sym.module is not None and needle in sym.module.lower())
        ]

    truncated = len(filtered) > params.max_symbols
    return FindSymbolsOutput(
        symbols=filtered[: params.max_symbols],
        total_symbols=len(filtered),
        truncated=truncated,
        commit_sha=commit_sha,
        cache_hit=cache_hit,
    )


def _module_candidates_for_file(rel_path: str) -> set[str]:
    pure = PurePosixPath(rel_path)
    parts = list(pure.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts:
        return set()
    candidates = {".".join(parts)}
    if parts[0] == "src" and len(parts) > 1:
        candidates.add(".".join(parts[1:]))
    return candidates


def _is_test_file(rel_path: str) -> bool:
    pure = PurePosixPath(rel_path)
    if not rel_path.endswith(".py"):
        return False
    name = pure.name.lower()
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or ("tests" in pure.parts and name != "conftest.py")
    )


def find_tests_for_file(
    params: FindTestsForFileInput,
    *,
    cache: RepositoryToolCache | None = None,
) -> FindTestsForFileOutput:
    """Identify candidate pytest files using AST symbol imports and naming conventions."""
    repo_root = Path(params.repo_path).resolve()
    if not repo_root.is_dir():
        raise FileNotFoundError(f"Repository directory does not exist: {params.repo_path!r}")

    _, safe_rel = validate_repo_path(repo_root, params.relative_path)
    active_cache = cache if cache is not None else _DEFAULT_CACHE

    inventory = list_repository_files(
        ListRepositoryFilesInput(repo_path=str(repo_root), max_files=1000),
        cache=active_cache,
    )
    symbol_out = find_symbols(
        FindSymbolsInput(repo_path=str(repo_root), max_symbols=1000),
        cache=active_cache,
    )
    # Query full cached index directly if >1000 symbols exist.
    cached_full = active_cache.get(repo_root, symbol_out.commit_sha, "symbol_index")
    all_symbols: list[SymbolEntry] = (
        cached_full if isinstance(cached_full, list) else symbol_out.symbols
    )

    target_stem = PurePosixPath(safe_rel).stem.lower()
    target_modules = _module_candidates_for_file(safe_rel)
    defined_names = {
        sym.name
        for sym in all_symbols
        if sym.path == safe_rel and sym.kind in {"function", "async_function", "class"}
    }

    scores: dict[str, int] = {}
    reasons_by_path: dict[str, list[str]] = {}

    def _add_reason(test_path: str, reason: str, weight: int) -> None:
        reasons = reasons_by_path.setdefault(test_path, [])
        if reason not in reasons:
            reasons.append(reason)
            scores[test_path] = scores.get(test_path, 0) + weight

    test_files = [entry.path for entry in inventory.files if _is_test_file(entry.path)]
    test_file_set = set(test_files)

    # 1. Naming conventions
    for test_path in test_files:
        name = PurePosixPath(test_path).name.lower()
        if name == f"test_{target_stem}.py" or name == f"{target_stem}_test.py":
            _add_reason(test_path, f"naming_convention:{name}", 3)
        elif target_stem and target_stem != "__init__" and target_stem in name:
            _add_reason(test_path, f"filename_match:{target_stem}", 1)

    # 2. Symbol-index import matching
    for sym in all_symbols:
        if sym.path not in test_file_set:
            continue
        if sym.kind not in {"import", "import_from"}:
            continue
        imported_mod = (sym.module or "").lstrip(".")
        if imported_mod and any(
            imported_mod == mod
            or imported_mod.startswith(f"{mod}.")
            or mod.endswith(f".{imported_mod}")
            for mod in target_modules
        ):
            _add_reason(sym.path, f"imports_module:{imported_mod}", 4)
        elif sym.kind == "import_from" and sym.name in defined_names:
            _add_reason(sym.path, f"imports_symbol:{sym.name}", 2)

    ranked = sorted(
        (TestCandidate(path=p, reasons=reasons_by_path[p], score=scores[p]) for p in scores),
        key=lambda item: (-item.score, item.path),
    )
    return FindTestsForFileOutput(
        target_file=safe_rel,
        candidates=ranked[: params.max_results],
        commit_sha=symbol_out.commit_sha,
    )
