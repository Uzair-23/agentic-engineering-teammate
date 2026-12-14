from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from github_client import GitHubIssue, GitHubIssueComment

MAX_ISSUE_SNAPSHOT_BYTES = 65_536  # 64 KiB hard cap for persisted issue_snapshot metadata


def _truncate_chars(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def _serialize_size(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _compute_content_hash(payload: dict[str, Any]) -> str:
    hashable = {
        "title": payload["title"],
        "body": payload["body"],
        "labels": payload["labels"],
        "author": payload["author"],
        "comments": payload["comments"],
    }
    canonical = json.dumps(
        hashable,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(canonical).hexdigest()}"


def build_issue_snapshot(
    issue: GitHubIssue,
    comments: list[GitHubIssueComment],
    *,
    max_comments: int,
    max_body_chars: int,
    max_snapshot_bytes: int = MAX_ISSUE_SNAPSHOT_BYTES,
    fetched_at: datetime | None = None,
) -> dict[str, Any]:
    """Build a size-capped, content-hashed, untrusted-marked issue snapshot payload."""
    resolved_fetched_at = fetched_at or datetime.now(UTC)

    if issue.body is None:
        bounded_body: str | None = None
        body_truncated = False
    else:
        bounded_body, body_truncated = _truncate_chars(issue.body, max_body_chars)

    bounded_comments: list[dict[str, Any]] = []
    for comment in comments[:max_comments]:
        comment_body, comment_truncated = _truncate_chars(comment.body, max_body_chars)
        bounded_comments.append(
            {
                "id": comment.id,
                "author": comment.author_login,
                "body": comment_body,
                "truncated": comment_truncated,
                "created_at": comment.created_at.isoformat(),
                "updated_at": comment.updated_at.isoformat(),
            }
        )

    comments_truncated = issue.comments_count > len(bounded_comments)
    snapshot_truncated = False

    snapshot: dict[str, Any] = {
        "schema_version": 1,
        "untrusted": True,
        "untrusted_source": "github_issue",
        "issue_number": issue.number,
        "title": issue.title,
        "body": bounded_body,
        "body_truncated": body_truncated,
        "state": issue.state,
        "labels": [label.name for label in issue.labels],
        "author": issue.author_login,
        "html_url": str(issue.html_url),
        "comments": bounded_comments,
        "comments_truncated": comments_truncated,
        "snapshot_truncated": snapshot_truncated,
        "fetched_at": resolved_fetched_at.isoformat(),
        "content_hash": "",
    }
    snapshot["content_hash"] = _compute_content_hash(snapshot)

    # Enforce the overall serialized size cap by dropping trailing comments, then trimming body.
    while _serialize_size(snapshot) > max_snapshot_bytes and snapshot["comments"]:
        snapshot["comments"].pop()
        snapshot["comments_truncated"] = True
        snapshot["snapshot_truncated"] = True
        snapshot["content_hash"] = _compute_content_hash(snapshot)

    if _serialize_size(snapshot) > max_snapshot_bytes and isinstance(snapshot["body"], str):
        overflow = _serialize_size(snapshot) - max_snapshot_bytes
        current_body = snapshot["body"]
        new_len = max(0, len(current_body) - overflow - 32)
        snapshot["body"] = current_body[:new_len]
        snapshot["body_truncated"] = True
        snapshot["snapshot_truncated"] = True
        snapshot["content_hash"] = _compute_content_hash(snapshot)
        while _serialize_size(snapshot) > max_snapshot_bytes and snapshot["body"]:
            snapshot["body"] = snapshot["body"][: max(0, len(snapshot["body"]) // 2)]
            snapshot["content_hash"] = _compute_content_hash(snapshot)

    return snapshot
