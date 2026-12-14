from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import load_settings
from app.db.session import create_async_engine_from_settings, create_session_factory
from app.models import GitHubInstallation, Repository, User

# PHASE 1 DEV PLACEHOLDER CONSTANTS: used only for local development seeding.
DEV_INSTALLATION_ID = 1
DEV_ACCOUNT_LOGIN = "dev-example-org"
DEV_ACCOUNT_TYPE = "Organization"
DEV_GITHUB_REPO_ID = 1001
DEV_REPO_OWNER = "dev-example-org"
DEV_REPO_NAME = "dev-sample-repo"


@dataclass(frozen=True)
class SeedResult:
    """Identifiers produced by the idempotent dev seed script."""

    user_id: UUID
    installation_id: UUID
    repository_id: UUID


async def seed_dev_data(
    session: AsyncSession,
    dev_user_email: str,
    *,
    dev_installation_id: int = DEV_INSTALLATION_ID,
) -> SeedResult:
    """Idempotently create placeholder dev user, GitHub installation, and repository."""
    user = (
        await session.execute(select(User).where(User.email == dev_user_email))
    ).scalar_one_or_none()
    if user is None:
        user = User(email=dev_user_email)
        session.add(user)
        await session.flush()

    installation = (
        await session.execute(
            select(GitHubInstallation).where(
                GitHubInstallation.installation_id == dev_installation_id,
            ),
        )
    ).scalar_one_or_none()
    if installation is None:
        installation = GitHubInstallation(
            user_id=user.id,
            installation_id=dev_installation_id,
            account_login=DEV_ACCOUNT_LOGIN,
            account_type=DEV_ACCOUNT_TYPE,
            permissions={"issues": "read", "metadata": "read", "dev_placeholder": True},
        )
        session.add(installation)
        await session.flush()
    elif installation.account_login is None:
        installation.account_login = DEV_ACCOUNT_LOGIN
        installation.account_type = DEV_ACCOUNT_TYPE

    repository = (
        await session.execute(
            select(Repository).where(
                Repository.installation_id == installation.id,
                Repository.owner == DEV_REPO_OWNER,
                Repository.name == DEV_REPO_NAME,
            ),
        )
    ).scalar_one_or_none()
    if repository is None:
        repository = Repository(
            installation_id=installation.id,
            github_repo_id=DEV_GITHUB_REPO_ID,
            owner=DEV_REPO_OWNER,
            name=DEV_REPO_NAME,
            default_branch="main",
            language="Python",
            is_private=False,
            size_kb=128,
            archived=False,
            is_active=True,
            synced_at=datetime.now(UTC),
        )
        session.add(repository)
        await session.flush()
    elif repository.github_repo_id < 0:
        repository.github_repo_id = DEV_GITHUB_REPO_ID
        repository.language = repository.language or "Python"
        repository.synced_at = repository.synced_at or datetime.now(UTC)

    await session.commit()
    return SeedResult(
        user_id=user.id,
        installation_id=installation.id,
        repository_id=repository.id,
    )


async def _run() -> None:
    settings = load_settings()
    engine = create_async_engine_from_settings(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            result = await seed_dev_data(session, str(settings.DEV_USER_EMAIL))
    finally:
        await engine.dispose()

    print(
        "[DEV PLACEHOLDER DATA] Seeded local dev records:\n"
        f"  user_id:         {result.user_id}\n"
        f"  installation_id: {result.installation_id}\n"
        f"  repository_id:   {result.repository_id} ({DEV_REPO_OWNER}/{DEV_REPO_NAME})"
    )


def main() -> None:
    """CLI entry point for seeding local Phase 1 dev data."""
    asyncio.run(_run())


if __name__ == "__main__":
    main()
