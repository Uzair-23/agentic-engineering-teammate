from __future__ import annotations

from typing import Annotated, cast

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.session import get_db_session
from app.models import User

DbSession = Annotated[AsyncSession, Depends(get_db_session)]


# PHASE 1 PLACEHOLDER: Authentication is stubbed to the configured dev user for local
# Phase 1 development only. Replace this dependency with real GitHub/session auth in Phase 2.
async def get_current_user(request: Request, session: DbSession) -> User:
    """Return the Phase 1 placeholder dev user matching DEV_USER_EMAIL."""
    settings = cast(Settings, request.app.state.settings)
    result = await session.execute(
        select(User).where(User.email == str(settings.DEV_USER_EMAIL)),
    )
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=(
                "Placeholder dev user is not seeded. "
                "Run `uv run python -m scripts.seed_dev_data` first."
            ),
        )
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]
