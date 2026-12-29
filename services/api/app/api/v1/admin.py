from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import func, select

from app.api.deps import AppSettings, CurrentUser, DbSession
from app.models import DeadLetter
from app.schemas import DeadLetterRead, PaginatedResponse
from app.services.audit import record_audit_log

router = APIRouter(prefix="/admin", tags=["admin"])


def _require_admin(current_user: CurrentUser, settings: AppSettings) -> None:
    allowed = {email.lower() for email in settings.ADMIN_EMAILS}
    if current_user.email.lower() not in allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "admin_required",
                "message": "Administrator access is required for this endpoint.",
            },
        )


@router.get("/dead-letters", response_model=PaginatedResponse[DeadLetterRead])
async def list_dead_letters(
    current_user: CurrentUser,
    session: DbSession,
    settings: AppSettings,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> PaginatedResponse[DeadLetterRead]:
    """Read-only list of dead-lettered Celery jobs for allowlisted admins."""
    _require_admin(current_user, settings)

    total = int((await session.execute(select(func.count(DeadLetter.id)))).scalar_one())
    rows = (
        (
            await session.execute(
                select(DeadLetter)
                .order_by(DeadLetter.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    await record_audit_log(
        session,
        actor_user_id=current_user.id,
        actor_type="user",
        action="admin_list_dead_letters",
        target_type="dead_letters",
        result="success",
        metadata={"limit": limit, "offset": offset, "total": total},
    )
    await session.commit()
    return PaginatedResponse[DeadLetterRead](
        items=[DeadLetterRead.model_validate(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )
