from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from repo_tools.editing import ApplyEditsInput, FileEdit, TextReplacement, apply_edits
from repo_tools.sandbox_cli import execute_sandbox_request


def test_apply_edits_atomic_modify_and_create(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

    out = apply_edits(
        ApplyEditsInput(
            repo_path=str(repo),
            allowed_paths=["src/app.py", "tests/test_app.py"],
            edits=[
                FileEdit(
                    path="src/app.py",
                    operation="modify",
                    replacements=[
                        TextReplacement(old_text="return a - b", new_text="return a + b")
                    ],
                ),
                FileEdit(
                    path="tests/test_app.py",
                    operation="create",
                    content="def test_add():\n    assert True\n",
                ),
            ],
        )
    )
    assert out.applied is True
    assert out.modified_files == ["src/app.py"]
    assert out.created_files == ["tests/test_app.py"]
    assert "return a + b" in (repo / "src" / "app.py").read_text(encoding="utf-8")
    assert (repo / "tests" / "test_app.py").is_file()


def test_apply_edits_all_or_nothing_reports_every_failure_and_leaves_disk_clean(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / ".git").mkdir()
    (repo / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (repo / "src" / "a.py").write_text("x = 1\nx = 1\n", encoding="utf-8")
    (repo / "src" / "b.py").write_text("y = 1\n", encoding="utf-8")

    out = apply_edits(
        ApplyEditsInput(
            repo_path=str(repo),
            allowed_paths=["src/a.py", "src/b.py", "src/c.py"],
            edits=[
                FileEdit(
                    path="src/b.py",
                    operation="modify",
                    replacements=[TextReplacement(old_text="y = 1", new_text="y = 2")],
                ),
                FileEdit(
                    path="src/a.py",
                    operation="modify",
                    replacements=[TextReplacement(old_text="x = 1", new_text="x = 2")],
                ),
                FileEdit(
                    path=".git/config",
                    operation="modify",
                    replacements=[TextReplacement(old_text="[core]", new_text="[evil]")],
                ),
                FileEdit(
                    path=".env",
                    operation="create",
                    content="SECRET=1\n",
                ),
                FileEdit(
                    path="src/not_allowed.py",
                    operation="create",
                    content="x = 1\n",
                ),
                FileEdit(
                    path="src/c.py",
                    operation="create",
                    content="bad\x00binary",
                ),
            ],
        )
    )
    assert out.applied is False
    assert out.modified_files == []
    assert out.created_files == []
    failed_paths = {f.path for f in out.failures}
    assert {"src/a.py", ".git/config", ".env", "src/not_allowed.py", "src/c.py"} <= failed_paths
    # src/b.py must NOT have been touched
    assert (repo / "src" / "b.py").read_text(encoding="utf-8") == "y = 1\n"
    assert not (repo / "src" / "not_allowed.py").exists()
    assert not (repo / ".env").exists()


def test_apply_edits_rolls_back_on_mid_batch_io_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "one.py").write_text("v = 1\n", encoding="utf-8")

    real_open = Path.open
    calls = 0

    def _failing_second_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        if "wb" in mode:
            calls += 1
            if calls == 2:
                raise OSError("Simulated EFBIG")
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _failing_second_open)

    out = apply_edits(
        ApplyEditsInput(
            repo_path=str(repo),
            allowed_paths=["src/one.py", "newdir/two.py"],
            edits=[
                FileEdit(
                    path="src/one.py",
                    operation="modify",
                    replacements=[TextReplacement(old_text="v = 1", new_text="v = 99")],
                ),
                FileEdit(
                    path="newdir/two.py",
                    operation="create",
                    content="hello = True\n",
                ),
            ],
        )
    )
    assert out.applied is False
    assert (repo / "src" / "one.py").read_text(encoding="utf-8") == "v = 1\n"
    assert not (repo / "newdir" / "two.py").exists()
    assert not (repo / "newdir").exists()


def test_apply_edits_rejects_symlinks_and_caps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1\n", encoding="utf-8")
    link = repo / "link.py"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        link.write_text("x = 1\n", encoding="utf-8")
        real_lstat = os.lstat

        def _fake_lstat(path: os.PathLike[str] | str, *args: Any, **kwargs: Any) -> os.stat_result:
            st = real_lstat(path, *args, **kwargs)
            if Path(path) == link:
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

        monkeypatch.setattr(os, "lstat", _fake_lstat)

    out = apply_edits(
        ApplyEditsInput(
            repo_path=str(repo),
            allowed_paths=["link.py"],
            edits=[
                FileEdit(
                    path="link.py",
                    operation="modify",
                    replacements=[TextReplacement(old_text="x = 1", new_text="x = 2")],
                )
            ],
        )
    )
    assert out.applied is False
    assert "Symlinks are forbidden" in out.failures[0].reason
    assert outside.read_text(encoding="utf-8") == "x = 1\n"

    cap_out = apply_edits(
        ApplyEditsInput(
            repo_path=str(repo),
            allowed_paths=["big.py"],
            max_file_bytes=10,
            edits=[FileEdit(path="big.py", operation="create", content="x = 'too long'\n")],
        )
    )
    assert cap_out.applied is False
    assert "max_file_bytes" in cap_out.failures[0].reason


def test_sandbox_cli_dispatch_list_read_and_apply(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("a = 1\n", encoding="utf-8")

    rc, res = execute_sandbox_request("list-files", {"repo_path": str(repo)})
    assert rc == 0 and res["ok"] is True

    rc, res = execute_sandbox_request(
        "read-file", {"repo_path": str(repo), "relative_path": "app.py"}
    )
    assert rc == 0 and res["result"]["content"] == "a = 1\n"

    rc, res = execute_sandbox_request(
        "apply-edits",
        {
            "repo_path": str(repo),
            "allowed_paths": ["app.py"],
            "edits": [
                {
                    "path": "app.py",
                    "operation": "modify",
                    "replacements": [{"old_text": "a = 1", "new_text": "a = 2"}],
                }
            ],
        },
    )
    assert rc == 0 and res["ok"] is True
    assert (repo / "app.py").read_text(encoding="utf-8") == "a = 2\n"
