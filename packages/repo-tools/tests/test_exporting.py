from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path

import pytest

from repo_tools.exporting import (
    ExportBinaryFileError,
    ExportFilesInput,
    ExportLimitError,
    ExportScopeError,
    export_workspace_files,
)
from repo_tools.security import PathTraversalError, SensitiveFileAccessError


def test_export_workspace_files_happy_path(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()
    target = tmp_path / "app" / "calc.py"
    raw = b"def add(a: int, b: int) -> int:\n    return a + b\n"
    target.write_bytes(raw)

    out = export_workspace_files(
        ExportFilesInput(
            repo_path=str(tmp_path),
            paths=["app/calc.py"],
            allowed_paths=["app/calc.py"],
        )
    )
    assert len(out.files) == 1
    item = out.files[0]
    assert item.path == "app/calc.py"
    assert item.size == len(raw)
    assert item.sha256 == hashlib.sha256(raw).hexdigest()
    assert base64.b64decode(item.content_base64) == raw
    assert out.total_bytes == len(raw)


def test_export_workspace_files_rejects_scope_binary_sensitive_and_caps(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "app" / "other.py").write_text("y = 2\n", encoding="utf-8")
    (tmp_path / "app" / "bin.dat").write_bytes(b"\x00\x01\x02")
    (tmp_path / "app" / "img.png").write_bytes(b"not-really-text")
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")

    with pytest.raises(ExportScopeError):
        export_workspace_files(
            ExportFilesInput(
                repo_path=str(tmp_path),
                paths=["app/other.py"],
                allowed_paths=["app/ok.py"],
            )
        )

    with pytest.raises(ExportBinaryFileError):
        export_workspace_files(
            ExportFilesInput(
                repo_path=str(tmp_path),
                paths=["app/bin.dat"],
                allowed_paths=["app/bin.dat"],
            )
        )

    with pytest.raises(ExportBinaryFileError):
        export_workspace_files(
            ExportFilesInput(
                repo_path=str(tmp_path),
                paths=["app/img.png"],
                allowed_paths=["app/img.png"],
            )
        )

    with pytest.raises(SensitiveFileAccessError):
        export_workspace_files(
            ExportFilesInput(
                repo_path=str(tmp_path),
                paths=[".env"],
                allowed_paths=["app/ok.py"],
            )
        )

    with pytest.raises(PathTraversalError):
        export_workspace_files(
            ExportFilesInput(
                repo_path=str(tmp_path),
                paths=["../secret.py"],
                allowed_paths=["app/ok.py"],
            )
        )

    # File size cap
    (tmp_path / "app" / "big.py").write_text("a" * 2048, encoding="utf-8")
    with pytest.raises(ExportLimitError):
        export_workspace_files(
            ExportFilesInput(
                repo_path=str(tmp_path),
                paths=["app/big.py"],
                allowed_paths=["app/big.py"],
                max_file_bytes=1024,
            )
        )

    # Total size cap
    with pytest.raises(ExportLimitError):
        export_workspace_files(
            ExportFilesInput(
                repo_path=str(tmp_path),
                paths=["app/ok.py", "app/other.py"],
                allowed_paths=["app/ok.py", "app/other.py"],
                max_total_bytes=8,
            )
        )


def test_export_workspace_files_rejects_symlinks(tmp_path: Path) -> None:
    target = tmp_path / "real.py"
    target.write_text("x = 1\n", encoding="utf-8")
    link = tmp_path / "link.py"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks require elevated privileges on this Windows host")

    with pytest.raises(PathTraversalError):
        export_workspace_files(
            ExportFilesInput(
                repo_path=str(tmp_path),
                paths=["link.py"],
                allowed_paths=["link.py"],
            )
        )
