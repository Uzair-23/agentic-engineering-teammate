from __future__ import annotations

from fastapi import APIRouter

from app.api.deps import CurrentUser
from app.schemas import UserRead

router = APIRouter(tags=["users"])


@router.get("/me", response_model=UserRead)
async def get_me(current_user: CurrentUser) -> UserRead:
    """Return the authenticated (Phase 1 placeholder) user."""
    return UserRead.model_validate(current_user)
