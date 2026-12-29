from __future__ import annotations

from fastapi import APIRouter

from app.api.v1.admin import router as admin_router
from app.api.v1.auth import router as auth_router
from app.api.v1.dashboard import router as dashboard_router
from app.api.v1.github import router as github_router
from app.api.v1.me import router as me_router
from app.api.v1.meta import router as meta_router
from app.api.v1.repositories import router as repositories_router
from app.api.v1.streams import router as streams_router
from app.api.v1.tasks import router as tasks_router
from app.api.v1.usage import router as usage_router
from app.api.v1.webhooks import router as webhooks_router

router = APIRouter(prefix="/api/v1")
router.include_router(admin_router)
router.include_router(auth_router)
router.include_router(me_router)
router.include_router(meta_router)
router.include_router(dashboard_router)
router.include_router(github_router)
router.include_router(repositories_router)
router.include_router(streams_router)
router.include_router(tasks_router)
router.include_router(usage_router)
router.include_router(webhooks_router)
