from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime
from typing import Any

import structlog
from fastapi import Request
from github_client import GitHubClientError
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AgentEvent,
    GitHubInstallation,
    PullRequest,
    Repository,
    WebhookDelivery,
    WebhookDeliveryStatus,
)
from app.services.github_sync import GitHubRepoListClient, sync_installation_repositories

MAX_WEBHOOK_BODY_BYTES = 1_048_576  # 1 MiB cap on raw GitHub webhook bodies

logger = structlog.get_logger(__name__)


class WebhookPayloadTooLargeError(ValueError):
    """Raised when a webhook request exceeds MAX_WEBHOOK_BODY_BYTES."""


class WebhookUpstreamSyncError(RuntimeError):
    """Raised when a downstream GitHub API sync fails during webhook processing."""


def verify_github_signature(
    secret: SecretStr,
    raw_body: bytes,
    signature_header: str | None,
) -> bool:
    """Verify X-Hub-Signature-256 against raw body bytes in constant time."""
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = (
        "sha256="
        + hmac.new(
            secret.get_secret_value().encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
    )
    return hmac.compare_digest(signature_header, expected)


async def read_bounded_raw_body(
    request: Request,
    *,
    max_bytes: int = MAX_WEBHOOK_BODY_BYTES,
) -> bytes:
    """Read raw request body bytes while enforcing a strict upper size limit."""
    raw_content_length = request.headers.get("content-length")
    if raw_content_length is not None:
        try:
            content_length = int(raw_content_length)
        except ValueError:
            content_length = -1
        if content_length > max_bytes:
            raise WebhookPayloadTooLargeError("Webhook payload exceeds maximum allowed size")

    chunks: list[bytes] = []
    total_bytes = 0
    async for chunk in request.stream():
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            raise WebhookPayloadTooLargeError("Webhook payload exceeds maximum allowed size")
        chunks.append(chunk)
    return b"".join(chunks)


def _extract_installation_id(payload: dict[str, Any]) -> int | None:
    installation = payload.get("installation")
    if not isinstance(installation, dict):
        return None
    inst_id = installation.get("id")
    if isinstance(inst_id, int) and not isinstance(inst_id, bool) and inst_id >= 1:
        return inst_id
    return None


def _parse_iso_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _apply_installation_payload(
    installation: GitHubInstallation,
    installation_payload: dict[str, Any],
) -> None:
    account = installation_payload.get("account")
    if isinstance(account, dict):
        login = account.get("login")
        account_type = account.get("type")
        if isinstance(login, str) and login:
            installation.account_login = login
        if isinstance(account_type, str) and account_type:
            installation.account_type = account_type

    permissions = installation_payload.get("permissions")
    if isinstance(permissions, dict):
        installation.permissions = {
            str(k): str(v) for k, v in permissions.items() if isinstance(k, str)
        }


_TRACKED_PR_ACTIONS = frozenset(
    {
        "opened",
        "closed",
        "reopened",
        "ready_for_review",
        "converted_to_draft",
        "synchronize",
    }
)


def _parse_iso_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


async def _handle_pull_request_event(
    session: AsyncSession,
    payload: dict[str, Any],
    *,
    action: str | None,
    now: datetime,
) -> WebhookDeliveryStatus:
    """Update tracked PullRequest state from GitHub pull_request webhooks."""
    if action not in _TRACKED_PR_ACTIONS:
        return WebhookDeliveryStatus.IGNORED

    pr_payload = payload.get("pull_request")
    repo_payload = payload.get("repository")
    if not isinstance(pr_payload, dict) or not isinstance(repo_payload, dict):
        return WebhookDeliveryStatus.IGNORED

    pr_number = pr_payload.get("number")
    if not isinstance(pr_number, int) or isinstance(pr_number, bool):
        return WebhookDeliveryStatus.IGNORED

    github_repo_id = repo_payload.get("id")
    full_name = repo_payload.get("full_name")

    stmt = (
        select(PullRequest)
        .join(Repository, PullRequest.repository_id == Repository.id)
        .where(PullRequest.pr_number == pr_number)
    )
    if isinstance(github_repo_id, int) and not isinstance(github_repo_id, bool):
        stmt = stmt.where(Repository.github_repo_id == github_repo_id)
    elif isinstance(full_name, str) and "/" in full_name:
        owner, name = full_name.split("/", 1)
        stmt = stmt.where(Repository.owner == owner, Repository.name == name)
    else:
        return WebhookDeliveryStatus.IGNORED

    pr_row = (await session.execute(stmt)).scalar_one_or_none()
    if pr_row is None:
        return WebhookDeliveryStatus.IGNORED

    if action in {"opened", "reopened"}:
        pr_row.pr_state = "draft" if bool(pr_payload.get("draft")) else "open"
    elif action == "ready_for_review":
        pr_row.pr_state = "open"
    elif action == "converted_to_draft":
        pr_row.pr_state = "draft"
    elif action == "closed":
        if pr_payload.get("merged") is True:
            pr_row.pr_state = "merged"
            pr_row.merged_at = _parse_iso_datetime(pr_payload.get("merged_at")) or now
        else:
            pr_row.pr_state = "closed"
    elif action == "synchronize":
        pr_row.head_modified_externally = True

    pr_row.updated_at = now
    session.add(
        AgentEvent(
            run_id=pr_row.run_id,
            agent="webhook",
            event_type=f"pull_request.{action}",
            payload={
                "pr_number": pr_number,
                "action": action,
                "pr_state": pr_row.pr_state,
                "head_modified_externally": pr_row.head_modified_externally,
                "merged_at": pr_row.merged_at.isoformat() if pr_row.merged_at else None,
            },
        )
    )
    return WebhookDeliveryStatus.PROCESSED


async def _handle_installation_event(
    session: AsyncSession,
    github_client: GitHubRepoListClient,
    payload: dict[str, Any],
    *,
    action: str | None,
    now: datetime,
) -> WebhookDeliveryStatus:
    gh_installation_id = _extract_installation_id(payload)
    if gh_installation_id is None or action not in {"created", "deleted", "suspend", "unsuspend"}:
        return WebhookDeliveryStatus.IGNORED

    installation = (
        await session.execute(
            select(GitHubInstallation).where(
                GitHubInstallation.installation_id == gh_installation_id,
            ),
        )
    ).scalar_one_or_none()
    if installation is None:
        return WebhookDeliveryStatus.IGNORED

    installation_obj = payload.get("installation")
    inst_payload = installation_obj if isinstance(installation_obj, dict) else {}

    if action == "created":
        _apply_installation_payload(installation, inst_payload)
        installation.suspended_at = None
        installation.deleted_at = None
        await session.flush()
        await sync_installation_repositories(session, github_client, installation)
        return WebhookDeliveryStatus.PROCESSED

    if action == "deleted":
        installation.deleted_at = now
        await session.execute(
            update(Repository)
            .where(
                Repository.installation_id == installation.id,
                Repository.is_active.is_(True),
            )
            .values(is_active=False, synced_at=now),
        )
        await session.flush()
        return WebhookDeliveryStatus.PROCESSED

    if action == "suspend":
        suspended_at = _parse_iso_timestamp(inst_payload.get("suspended_at")) or now
        installation.suspended_at = suspended_at
        await session.flush()
        return WebhookDeliveryStatus.PROCESSED

    # action == "unsuspend"
    installation.suspended_at = None
    await session.flush()
    return WebhookDeliveryStatus.PROCESSED


async def _handle_installation_repositories_event(
    session: AsyncSession,
    github_client: GitHubRepoListClient,
    payload: dict[str, Any],
    *,
    action: str | None,
) -> WebhookDeliveryStatus:
    gh_installation_id = _extract_installation_id(payload)
    if gh_installation_id is None or action not in {"added", "removed"}:
        return WebhookDeliveryStatus.IGNORED

    installation = (
        await session.execute(
            select(GitHubInstallation).where(
                GitHubInstallation.installation_id == gh_installation_id,
                GitHubInstallation.deleted_at.is_(None),
            ),
        )
    ).scalar_one_or_none()
    if installation is None:
        return WebhookDeliveryStatus.IGNORED

    await sync_installation_repositories(session, github_client, installation)
    return WebhookDeliveryStatus.PROCESSED


async def process_github_webhook(
    session: AsyncSession,
    github_client: GitHubRepoListClient,
    *,
    delivery_id: str,
    event: str,
    payload: dict[str, Any],
) -> str:
    """Persist delivery idempotently and process supported GitHub events in one transaction."""
    raw_action = payload.get("action")
    action = raw_action if isinstance(raw_action, str) and raw_action else None
    gh_installation_id = _extract_installation_id(payload)

    insert_stmt = (
        pg_insert(WebhookDelivery)
        .values(
            delivery_id=delivery_id,
            event=event,
            action=action,
            installation_id=gh_installation_id,
            status=WebhookDeliveryStatus.RECEIVED,
        )
        .on_conflict_do_nothing(index_elements=["delivery_id"])
        .returning(WebhookDelivery.id)
    )
    inserted_id = (await session.execute(insert_stmt)).scalar_one_or_none()
    if inserted_id is None:
        logger.info(
            "github_webhook_duplicate",
            delivery_id=delivery_id,
            webhook_event=event,
            action=action,
        )
        return "duplicate"

    delivery = (
        await session.execute(select(WebhookDelivery).where(WebhookDelivery.id == inserted_id))
    ).scalar_one()

    now = datetime.now(UTC)
    logger.info(
        "github_webhook_received",
        delivery_id=delivery_id,
        webhook_event=event,
        action=action,
        github_installation_id=gh_installation_id,
    )

    try:
        async with session.begin_nested():
            if event == "ping":
                outcome = WebhookDeliveryStatus.PROCESSED
            elif event == "installation":
                outcome = await _handle_installation_event(
                    session,
                    github_client,
                    payload,
                    action=action,
                    now=now,
                )
            elif event == "installation_repositories":
                outcome = await _handle_installation_repositories_event(
                    session,
                    github_client,
                    payload,
                    action=action,
                )
            elif event == "pull_request":
                outcome = await _handle_pull_request_event(
                    session,
                    payload,
                    action=action,
                    now=now,
                )
            else:
                outcome = WebhookDeliveryStatus.IGNORED
    except GitHubClientError as exc:
        delivery.status = WebhookDeliveryStatus.FAILED
        delivery.processed_at = datetime.now(UTC)
        delivery.error = type(exc).__name__
        await session.commit()
        logger.warning(
            "github_webhook_sync_failed",
            delivery_id=delivery_id,
            webhook_event=event,
            action=action,
            github_installation_id=gh_installation_id,
            error_type=type(exc).__name__,
            status_code=exc.status_code,
        )
        raise WebhookUpstreamSyncError("Failed to sync repositories from GitHub") from exc

    delivery.status = outcome
    delivery.processed_at = datetime.now(UTC)
    await session.commit()

    logger.info(
        "github_webhook_handled",
        delivery_id=delivery_id,
        webhook_event=event,
        action=action,
        github_installation_id=gh_installation_id,
        outcome=outcome.value,
    )
    return outcome.value
