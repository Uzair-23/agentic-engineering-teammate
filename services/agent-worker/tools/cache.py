from __future__ import annotations

import hashlib
import threading
from pathlib import Path
from typing import Any


def resolve_commit_sha(repo_root: Path) -> str:
    """Read HEAD commit SHA statically from .git without executing hooks or repo code."""
    git_dir = repo_root / ".git"
    head_file = git_dir / "HEAD"
    if head_file.is_file():
        try:
            head_raw = head_file.read_text(encoding="utf-8", errors="replace").strip()
            if head_raw.startswith("ref:"):
                ref_rel = head_raw.split(":", 1)[1].strip()
                ref_path = git_dir / Path(ref_rel)
                if ref_path.is_file():
                    sha = ref_path.read_text(encoding="utf-8", errors="replace").strip()
                    if sha:
                        return sha
                packed_refs = git_dir / "packed-refs"
                if packed_refs.is_file():
                    for line in packed_refs.read_text(
                        encoding="utf-8", errors="replace"
                    ).splitlines():
                        if not line or line.startswith(("#", "^")):
                            continue
                        parts = line.split(" ", 1)
                        if len(parts) == 2 and parts[1].strip() == ref_rel:
                            return parts[0].strip()
            elif head_raw:
                return head_raw
        except OSError:
            pass

    # Fallback for non-git temp directories in tests: deterministic directory signature.
    digest = hashlib.sha256()
    digest.update(str(repo_root.resolve()).encode("utf-8"))
    return f"no-git-{digest.hexdigest()[:16]}"


class RepositoryToolCache:
    """Thread-safe cache of deterministic repo results keyed by `(repo_root, commit_sha)`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_sha_by_repo: dict[str, str] = {}
        self._entries: dict[tuple[str, str, str], Any] = {}

    def _repo_key(self, repo_root: Path) -> str:
        return str(repo_root.resolve())

    def get(self, repo_root: Path, commit_sha: str, namespace: str) -> Any | None:
        repo_key = self._repo_key(repo_root)
        with self._lock:
            prev_sha = self._active_sha_by_repo.get(repo_key)
            if prev_sha is not None and prev_sha != commit_sha:
                self._evict_repo_unlocked(repo_key)
            return self._entries.get((repo_key, commit_sha, namespace))

    def set(self, repo_root: Path, commit_sha: str, namespace: str, value: Any) -> None:
        repo_key = self._repo_key(repo_root)
        with self._lock:
            prev_sha = self._active_sha_by_repo.get(repo_key)
            if prev_sha is not None and prev_sha != commit_sha:
                self._evict_repo_unlocked(repo_key)
            self._active_sha_by_repo[repo_key] = commit_sha
            self._entries[(repo_key, commit_sha, namespace)] = value

    def invalidate(self, repo_root: Path, commit_sha: str | None = None) -> None:
        repo_key = self._repo_key(repo_root)
        with self._lock:
            if commit_sha is None:
                self._evict_repo_unlocked(repo_key)
                self._active_sha_by_repo.pop(repo_key, None)
            else:
                keys = [k for k in self._entries if k[0] == repo_key and k[1] == commit_sha]
                for key in keys:
                    del self._entries[key]

    def _evict_repo_unlocked(self, repo_key: str) -> None:
        keys = [k for k in self._entries if k[0] == repo_key]
        for key in keys:
            del self._entries[key]
