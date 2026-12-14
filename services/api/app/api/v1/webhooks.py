from __future__ import annotations

import json
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status

from app.api.deps import AppSettings, DbSession, GitHubAppClient, require_github_enabled
from app.schemas import WebhookAckResponse
from app.services.github_webhooks import (
    WebhookPayloadTooLargeError,
    WebhookUpstreamSyncError,
    process_github_webhook,
    read_bounded_raw_body,
    verify_github_signature,
)

router = APIRouter(
    prefix="/webhooks",
    tags=["webhooks"],
    dependencies=[Depends(require_github_enabled)],
)

logger = structlog.get_logger(__name__)


@router.post("/github", response_model=WebhookAckResponse)
async def receive_github_webhook(
    request: Request,
    settings: AppSettings,
    session: DbSession,
    github_client: GitHubAppClient,
    x_hub_signature_256: Annotated[str | None, Header(alias="X-Hub-Signature-256")] = None,
    x_github_delivery: Annotated[str | None, Header(alias="X-GitHub-Delivery")] = None,
    x_github_event: Annotated[str | None, Header(alias="X-GitHub-Event")] = None,
) -> WebhookAckResponse:
    """Verify, deduplicate, and process GitHub App webhooks in a single transaction."""
    assert settings.GITHUB_WEBHOOK_SECRET is not None

    try:
        raw_body = await read_bounded_raw_body(request)
    except WebhookPayloadTooLargeError as exc:
        logger.warning("github_webhook_payload_too_large")
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="Webhook payload exceeds maximum allowed size",
        ) from exc

    # Verify HMAC-SHA256 over raw bytes before parsing JSON.
    if not verify_github_signature(
        settings.GITHUB_WEBHOOK_SECRET,
        raw_body,
        x_hub_signature_256,
    ):
        logger.warning(
            "github_webhook_invalid_signature",
            has_signature=bool(x_hub_signature_256),
            delivery_id=x_github_delivery,
            webhook_event=x_github_event,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing webhook signature",
        )

    delivery_id = (x_github_delivery or "").strip()
    event = (x_github_event or "").strip()
    if not delivery_id or len(delivery_id) > 255:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="X-GitHub-Delivery header is required",
        )
    if not event or len(event) > 100:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="X-GitHub-Event header is required",
        )

    try:
        decoded = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook body must be valid UTF-8 JSON",
        ) from exc

    if not isinstance(decoded, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook JSON body must be an object",
        )

    try:
        outcome = await process_github_webhook(
            session,
            github_client,
            delivery_id=delivery_id,
            event=event,
            payload=decoded,
        )
    except WebhookUpstreamSyncError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to synchronize repositories from GitHub",
        ) from exc

    return WebhookAckResponse(status=outcome)
