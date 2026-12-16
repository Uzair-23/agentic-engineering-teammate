from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from tools.cache import RepositoryToolCache, resolve_commit_sha
from tools.cli import main as cli_main
from tools.repo import (
    find_symbols,
    find_tests_for_file,
    get_repository_metadata,
    list_repository_files,
    read_file,
    search_code,
)
from tools.schemas import (
    FindSymbolsInput,
    FindTestsForFileInput,
    GetRepositoryMetadataInput,
    ListRepositoryFilesInput,
    ReadFileInput,
    SearchCodeInput,
)
from tools.security import (
    PathTraversalError,
    SensitiveFileAccessError,
    ToolTimeoutError,
)


def _create_sample_repo(root: Path, *, commit_sha: str = "a" * 40) -> Path:
    repo = root / "sample_repo"
    (repo / ".git" / "refs" / "heads").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (repo / ".git" / "refs" / "heads" / "main").write_text(f"{commit_sha}\n", encoding="utf-8")

    (repo / "pyproject.toml").write_text(
        '[project]\nname = "widget"\n[project.scripts]\nwidget-cli = "widget.cli:main"\n'
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
        encoding="utf-8",
    )
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (repo / "src" / "widget").mkdir(parents=True)
    (repo / "src" / "widget" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "src" / "widget" / "slicing.py").write_text(
        "def truncate(text: str, limit: int) -> str:\n"
        "    if limit <= 0:\n"
        "        return ''\n"
        "    return text[:limit]\n\n"
        "class TextHelper:\n"
        "    def clean(self, value: str) -> str:\n"
        "        return value.strip()\n",
        encoding="utf-8",
    )
    (repo / "src" / "widget" / "cli.py").write_text(
        "def main() -> None:\n    print('ok')\n",
        encoding="utf-8",
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_slicing.py").write_text(
        "from widget.slicing import truncate\n\n"
        "def test_truncate_basic() -> None:\n"
        "    assert truncate('hello', 2) == 'he'\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_other.py").write_text(
        "from widget.slicing import TextHelper\n\n"
        "def test_helper() -> None:\n"
        "    assert TextHelper().clean(' a ') == 'a'\n",
        encoding="utf-8",
    )

    # Ignored directories & binaries & oversized & sensitive files
    (repo / ".venv" / "lib").mkdir(parents=True)
    (repo / ".venv" / "lib" / "ignored.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "node_modules" / "pkg" / "index.js").write_text("console.log(1)\n", encoding="utf-8")
    (repo / "dist").mkdir()
    (repo / "dist" / "bundle.py").write_text("y = 2\n", encoding="utf-8")
    (repo / "blob.bin").write_bytes(b"\x00\x01\x02binary")
    (repo / "huge.py").write_text("a = 1\n" * 100_000, encoding="utf-8")
    (repo / ".env").write_text("SECRET_KEY=topsecret\n", encoding="utf-8")
    (repo / ".env.local").write_text("TOKEN=abc\n", encoding="utf-8")
    (repo / "private.pem").write_text("-----BEGIN RSA PRIVATE KEY-----\n", encoding="utf-8")
    (repo / "api.key").write_text("secret-key\n", encoding="utf-8")
    (repo / "id_rsa").write_text("ssh-key\n", encoding="utf-8")
    (repo / "credentials.json").write_text('{"secret": "123"}\n', encoding="utf-8")

    return repo


def test_metadata_inventory_symbols_and_tests_finder(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path)
    cache = RepositoryToolCache()

    meta = get_repository_metadata(GetRepositoryMetadataInput(repo_path=str(repo)), cache=cache)
    assert meta.language == "python"
    assert meta.package_manager == "uv"
    assert meta.test_framework == "pytest"
    assert "widget-cli=widget.cli:main" in meta.entry_points
    assert "src/widget/cli.py" in meta.entry_points
    assert meta.layout["src_layout"] is True
    assert meta.layout["tests_dir"] is True
    assert meta.cache_hit is False

    meta_cached = get_repository_metadata(
        GetRepositoryMetadataInput(repo_path=str(repo)), cache=cache
    )
    assert meta_cached.cache_hit is True

    inv = list_repository_files(
        ListRepositoryFilesInput(repo_path=str(repo), max_file_bytes=50_000),
        cache=cache,
    )
    paths = {entry.path for entry in inv.files}
    assert "src/widget/slicing.py" in paths
    assert "tests/test_slicing.py" in paths
    assert ".venv/lib/ignored.py" not in paths
    assert "node_modules/pkg/index.js" not in paths
    assert "dist/bundle.py" not in paths
    assert "blob.bin" not in paths
    assert "huge.py" not in paths
    for secret in (".env", ".env.local", "private.pem", "api.key", "id_rsa", "credentials.json"):
        assert secret not in paths

    syms = find_symbols(
        FindSymbolsInput(repo_path=str(repo), query="truncate"),
        cache=cache,
    )
    assert any(s.name == "truncate" and s.path == "src/widget/slicing.py" for s in syms.symbols)
    assert syms.cache_hit is False
    syms_cached = find_symbols(
        FindSymbolsInput(repo_path=str(repo), query="truncate"),
        cache=cache,
    )
    assert syms_cached.cache_hit is True

    tests_out = find_tests_for_file(
        FindTestsForFileInput(repo_path=str(repo), relative_path="src/widget/slicing.py"),
        cache=cache,
    )
    candidate_paths = [c.path for c in tests_out.candidates]
    assert candidate_paths[0] == "tests/test_slicing.py"
    assert "tests/test_other.py" in candidate_paths


def test_commit_sha_cache_invalidation(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path, commit_sha="1" * 40)
    cache = RepositoryToolCache()

    first = list_repository_files(ListRepositoryFilesInput(repo_path=str(repo)), cache=cache)
    second = list_repository_files(ListRepositoryFilesInput(repo_path=str(repo)), cache=cache)
    assert first.cache_hit is False
    assert second.cache_hit is True

    # Simulate commit SHA advance; old SHA cache entry must miss/invalidate.
    (repo / ".git" / "refs" / "heads" / "main").write_text("2" * 40 + "\n", encoding="utf-8")
    assert resolve_commit_sha(repo) == "2" * 40
    third = list_repository_files(ListRepositoryFilesInput(repo_path=str(repo)), cache=cache)
    assert third.cache_hit is False
    assert third.commit_sha == "2" * 40


def test_read_file_caps_and_security_denylist(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path)
    out = read_file(
        ReadFileInput(
            repo_path=str(repo),
            relative_path="src/widget/slicing.py",
            start_line=1,
            end_line=3,
        )
    )
    assert out.start_line == 1
    assert out.end_line == 3
    assert "def truncate" in out.content
    assert out.truncated is True

    # Traversal and absolute paths rejected
    bad_paths = (
        "../outside.txt",
        "src/../../outside.txt",
        "/etc/passwd",
        "C:\\Windows\\win.ini",
    )
    for bad_path in bad_paths:
        with pytest.raises(PathTraversalError):
            read_file(ReadFileInput(repo_path=str(repo), relative_path=bad_path))

    # Sensitive denylist rejected
    for secret in (".env", ".env.local", "private.pem", "api.key", "id_rsa", "credentials.json"):
        with pytest.raises(SensitiveFileAccessError):
            read_file(ReadFileInput(repo_path=str(repo), relative_path=secret))


def test_read_file_rejects_escaping_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _create_sample_repo(tmp_path)
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("outside", encoding="utf-8")
    escape_link = repo / "escape.py"
    try:
        os.symlink(outside, escape_link)
    except (OSError, NotImplementedError):
        # Windows without symlink privilege: simulate an escaping symlink via lstat + resolve.
        escape_link.write_text("placeholder", encoding="utf-8")
        real_lstat = os.lstat
        real_resolve = Path.resolve

        def _fake_lstat(path: os.PathLike[str] | str, *args: Any, **kwargs: Any) -> os.stat_result:
            st = real_lstat(path, *args, **kwargs)
            if Path(path) == escape_link:
                import stat as stat_mod

                return os.stat_result(
                    (
                        stat_mod.S_IFLNK | 0o777,
                        st.st_ino,
                        st.st_dev,
                        st.st_nlink,
                        st.st_uid,
                        st.st_gid,
                        st.st_size,
                        st.st_atime,
                        st.st_mtime,
                        st.st_ctime,
                    )
                )
            return st

        def _fake_resolve(self: Path, strict: bool = False) -> Path:
            if self == escape_link:
                return outside
            return real_resolve(self, strict=strict)

        monkeypatch.setattr(os, "lstat", _fake_lstat)
        monkeypatch.setattr(Path, "resolve", _fake_resolve)

    with pytest.raises(PathTraversalError):
        read_file(ReadFileInput(repo_path=str(repo), relative_path="escape.py"))


def test_zero_code_execution_or_import_during_tools(tmp_path: Path) -> None:
    repo = _create_sample_repo(tmp_path)
    sentinel = tmp_path / "executed.txt"
    evil_file = repo / "src" / "widget" / "evil.py"
    evil_file.write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('pwned')\n",
        encoding="utf-8",
    )

    cache = RepositoryToolCache()
    get_repository_metadata(GetRepositoryMetadataInput(repo_path=str(repo)), cache=cache)
    find_symbols(FindSymbolsInput(repo_path=str(repo)), cache=cache)
    read_file(ReadFileInput(repo_path=str(repo), relative_path="src/widget/evil.py"))
    assert not sentinel.exists()


def test_search_code_ripgrep_parsing_timeout_and_denylist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _create_sample_repo(tmp_path)

    # Test with mocked ripgrep subprocess (deterministic across environments without rg binary)
    rg_lines = "\n".join(
        [
            json.dumps(
                {
                    "type": "match",
                    "data": {
                        "path": {"text": str(repo / ".env")},
                        "line_number": 1,
                        "lines": {"text": "SECRET_KEY=topsecret\n"},
                    },
                }
            ),
            json.dumps(
                {
                    "type": "match",
                    "data": {
                        "path": {"text": str(repo / "src" / "widget" / "slicing.py")},
                        "line_number": 1,
                        "lines": {"text": "def truncate(text: str, limit: int) -> str:\n"},
                    },
                }
            ),
        ]
    )

    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/rg")
    fake_proc = MagicMock()
    fake_proc.returncode = 0
    fake_proc.communicate.return_value = (rg_lines, "")
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: fake_proc)

    res = search_code(SearchCodeInput(repo_path=str(repo), query="truncate", max_results=10))
    assert len(res.matches) == 1
    assert res.matches[0].path == "src/widget/slicing.py"
    assert res.matches[0].line_number == 1

    # Timeout kills subprocess and raises ToolTimeoutError
    timeout_proc = MagicMock()
    timeout_proc.communicate.side_effect = [
        subprocess.TimeoutExpired(cmd="rg", timeout=1.0),
        ("", ""),
    ]
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: timeout_proc)
    with pytest.raises(ToolTimeoutError):
        search_code(SearchCodeInput(repo_path=str(repo), query="truncate", timeout_seconds=1.0))
    timeout_proc.kill.assert_called_once()


def test_tools_cli_metadata_read_and_symbols(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _create_sample_repo(tmp_path)

    assert cli_main(["--path", str(repo), "metadata"]) == 0
    meta_json = json.loads(capsys.readouterr().out)
    assert meta_json["language"] == "python"

    read_rc = cli_main(
        [
            "--path",
            str(repo),
            "read",
            "src/widget/slicing.py",
            "--start-line",
            "1",
            "--end-line",
            "2",
        ]
    )
    assert read_rc == 0
    read_json = json.loads(capsys.readouterr().out)
    assert "def truncate" in read_json["content"]

    assert cli_main(["--path", str(repo), "symbols", "--query", "truncate"]) == 0
    sym_json = json.loads(capsys.readouterr().out)
    assert sym_json["symbols"][0]["name"] == "truncate"

    assert cli_main(["--path", str(repo), "read", ".env"]) == 1
    assert "blocked by policy" in capsys.readouterr().err
