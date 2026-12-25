from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from runner.docker_adapter import DockerBackend
from runner.policy_audit import LABEL_CREATED_AT, LABEL_MANAGED, LABEL_RUN_ID

_LOGGER = structlog.get_logger("sandbox_worker.runner.reaper")


@dataclass(frozen=True)
class ReaperReport:
    """Counts of expired/orphan containers and volumes cleaned up by a sweep."""

    removed_containers: tuple[str, ...]
    removed_volumes: tuple[str, ...]


def _parse_created_at(labels: dict[str, Any], fallback_created: Any = None) -> datetime | None:
    raw = labels.get(LABEL_CREATED_AT)
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
        except ValueError:
            pass
    if isinstance(fallback_created, str) and fallback_created.strip():
        try:
            dt = datetime.fromisoformat(fallback_created.strip().replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
        except ValueError:
            pass
    return None


def reap_expired_and_orphan_sandboxes_sync(
    docker_backend: DockerBackend,
    *,
    max_lifetime_minutes: int,
    clean_all_orphans: bool = False,
    now: datetime | None = None,
) -> ReaperReport:
    """Remove expired managed containers/volumes and unattached orphan volumes.

    When `clean_all_orphans=True` (startup sweep), any managed container whose
    `agentic.created_at` is expired or missing, any leftover checkout container, and
    any managed volume with no remaining container is removed.
    """
    current_time = now if now is not None else datetime.now(UTC)
    max_age = timedelta(minutes=max_lifetime_minutes)

    containers = docker_backend.list_containers(
        all_containers=True,
        label_filters=[f"{LABEL_MANAGED}=true"],
    )

    removed_containers: list[str] = []
    surviving_run_ids: set[str] = set()
    expired_run_ids: set[str] = set()

    for attrs in containers:
        cid = str(attrs.get("Id") or "")
        labels = (attrs.get("Config") or {}).get("Labels") or {}
        run_id = str(labels.get(LABEL_RUN_ID) or "")
        kind = str(labels.get("agentic.kind") or "")
        created_at = _parse_created_at(labels, attrs.get("Created"))

        is_expired = created_at is None or (current_time - created_at) > max_age
        is_leftover_checkout = clean_all_orphans and kind in {
            "checkout",
            "selftest-seed",
            "deps-install",
            "deps-inspect",
        }

        if is_expired or is_leftover_checkout:
            if cid:
                docker_backend.remove_container(cid, force=True)
                removed_containers.append(cid)
            if run_id:
                expired_run_ids.add(run_id)
        elif run_id:
            surviving_run_ids.add(run_id)

    volumes = docker_backend.list_volumes(label_filters=[f"{LABEL_MANAGED}=true"])
    removed_volumes: list[str] = []

    for vol in volumes:
        vname = str(vol.get("Name") or "")
        if not vname:
            continue
        labels = vol.get("Labels") or {}
        run_id = str(labels.get(LABEL_RUN_ID) or "")
        created_at = _parse_created_at(labels, vol.get("CreatedAt"))
        is_expired = created_at is None or (current_time - created_at) > max_age
        is_orphan = not run_id or run_id not in surviving_run_ids

        if (run_id in expired_run_ids) or is_expired or (clean_all_orphans and is_orphan):
            docker_backend.remove_volume(vname, force=True)
            removed_volumes.append(vname)

    if removed_containers or removed_volumes:
        _LOGGER.info(
            "sandbox_reaper_sweep",
            removed_containers=len(removed_containers),
            removed_volumes=len(removed_volumes),
            startup=clean_all_orphans,
        )

    return ReaperReport(
        removed_containers=tuple(removed_containers),
        removed_volumes=tuple(removed_volumes),
    )


async def reap_expired_and_orphan_sandboxes(
    docker_backend: DockerBackend,
    *,
    max_lifetime_minutes: int,
    clean_all_orphans: bool = False,
    now: datetime | None = None,
) -> ReaperReport:
    """Async wrapper around the synchronous Docker reaper sweep."""
    return await asyncio.to_thread(
        reap_expired_and_orphan_sandboxes_sync,
        docker_backend,
        max_lifetime_minutes=max_lifetime_minutes,
        clean_all_orphans=clean_all_orphans,
        now=now,
    )


class SandboxReaperLoop:
    """Periodic background reaper scheduled in FastAPI lifespan."""

    def __init__(
        self,
        docker_backend: DockerBackend,
        *,
        max_lifetime_minutes: int,
        interval_seconds: float,
    ) -> None:
        self._docker = docker_backend
        self._max_lifetime_minutes = max_lifetime_minutes
        self._interval_seconds = interval_seconds
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Perform an immediate startup orphan sweep, then start periodic reaper loop."""
        await reap_expired_and_orphan_sandboxes(
            self._docker,
            max_lifetime_minutes=self._max_lifetime_minutes,
            clean_all_orphans=True,
        )
        self._task = asyncio.create_task(self._run_loop(), name="sandbox-reaper")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run_loop(self) -> None:
        while True:
            await asyncio.sleep(self._interval_seconds)
            try:
                await reap_expired_and_orphan_sandboxes(
                    self._docker,
                    max_lifetime_minutes=self._max_lifetime_minutes,
                    clean_all_orphans=False,
                )
            except Exception as exc:
                _LOGGER.warning("sandbox_reaper_error", error=str(exc))
