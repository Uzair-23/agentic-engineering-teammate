from __future__ import annotations

from fastapi import APIRouter
from shared_schemas import get_failure_reason_catalog

from app.schemas.dashboard import FailureReasonsResponse

router = APIRouter(prefix="/meta", tags=["meta"])


@router.get("/failure-reasons", response_model=FailureReasonsResponse)
async def list_failure_reasons() -> FailureReasonsResponse:
    """Return the complete catalog of canonical failure reasons and recovery actions."""
    return FailureReasonsResponse(items=get_failure_reason_catalog())
