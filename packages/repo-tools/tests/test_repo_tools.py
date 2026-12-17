from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from repo_tools import (
    ListRepositoryFilesInput,
    PathTraversalError,
    ReadFileInput,
    SensitiveFileAccessError,
    list_repository_files,
    read_file,
)
from repo_tools.cli import main as cli_main


def test_repo_tools_list_read_and_security(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")

    listing = list_repository_files(ListRepositoryFilesInput(repo_path=str(repo)))
    assert [f.path for f in listing.files] == ["src/app.py"]

    content = read_file(
        ReadFileInput(repo_path=str(repo), relative_path="src/app.py", start_line=1, end_line=2)
    )
    assert content.content == "line1\nline2\n"

    with pytest.raises(PathTraversalError):
        read_file(ReadFileInput(repo_path=str(repo), relative_path="../outside.txt"))

    with pytest.raises(SensitiveFileAccessError):
        read_file(ReadFileInput(repo_path=str(repo), relative_path=".env"))


def test_repo_tools_cli_list_files(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "main.py").write_text("print('hi')\n", encoding="utf-8")
    assert os.path.isdir(repo)

    assert cli_main(["--path", str(repo), "list-files"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [item["path"] for item in payload["files"]] == ["main.py"]
