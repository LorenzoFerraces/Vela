"""Postgres-backed registry for async deploy jobs (202 + polled status).

Jobs are persisted in the ``deploy_jobs`` table so they survive process
restarts. Terminal rows are retained for ``OUTCOME_RETENTION_HOURS`` (24 h) so
the deploy-success metric sees its full window, while ``active()`` hides
terminals older than ``TERMINAL_JOB_TTL`` (300 s) to keep the poller's terminal
state visible. Detached worker task handles stay on the event loop (workers are
coroutines; Docker SDK work already runs in the threadpool).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

from sqlalchemy import delete, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exceptions import (
    ImageBuildError,
    NeedsBuildOverrideError,
    ProviderConnectionError,
    VelaError,
)
from app.db.models import DeployJobRecord

DeployJobKind = Literal["container", "stack"]
DeployJobStatus = Literal["in_progress", "succeeded", "failed"]

logger = logging.getLogger(__name__)

TERMINAL_JOB_TTL = 300  # seconds a terminal job stays visible to pollers
# Retain terminal rows longer than the poller window so the 24h deploy-success
# metric in prometheus.py sees outcomes that have aged out of ``active()``.
OUTCOME_RETENTION_HOURS = 24
JOB_HEARTBEAT_INTERVAL_SECONDS = 15
JOB_HEARTBEAT_STALE_SECONDS = 90
STALE_SWEEP_INTERVAL_SECONDS = 15
ABANDONED_JOB_ERROR: dict[str, Any] = {
    "code": "deploy_failed",
    "detail": "worker heartbeat expired",
}


GENERIC_DEPLOY_FAILURE_DETAIL = "Deploy failed due to an unexpected error."


def _as_utc(value: datetime) -> datetime:
    """SQLite returns naive datetimes; restore UTC for the public job payload."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def classify_deploy_error(exc: Exception) -> dict[str, Any]:
    """Map a worker exception to the client-facing job error contract."""
    if isinstance(exc, NeedsBuildOverrideError):
        content = exc.api_response_content()
        return {"code": content["code"], "detail": content["detail"]}
    if isinstance(exc, ImageBuildError):
        build_log = exc.build_log or ""
        return {
            "code": "build_failed",
            "detail": str(exc),
            "build_log": build_log[-65536:],
        }
    if isinstance(exc, ProviderConnectionError):
        return {"code": "provider_unavailable", "detail": str(exc)}
    if isinstance(exc, VelaError):
        return {"code": "deploy_failed", "detail": str(exc)}
    return {"code": "deploy_failed", "detail": GENERIC_DEPLOY_FAILURE_DETAIL}


@dataclass
class DeployServiceProgress:
    """Per-service progress for stack jobs (deploy/topo order)."""

    name: str
    state: str = "pending"  # pending | building | starting | running | failed


@dataclass
class DeployJob:
    kind: DeployJobKind
    project_id: uuid.UUID
    user_id: uuid.UUID
    name: str
    source_label: str = ""
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: DeployJobStatus = "in_progress"
    phase: str = "queued"
    phase_detail: str | None = None
    services: list[DeployServiceProgress] = field(default_factory=list)
    error: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    created_at: datetime = field(
        default_factory=lambda: datetime.now(UTC)
    )
    finished_at: datetime | None = None


class DeployJobRegistry:
    """Deploy job store and detached-worker task holder (event-loop only)."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self._tasks: dict[str, asyncio.Task[None]] = {}

    async def create(
        self,
        *,
        kind: DeployJobKind,
        project_id: uuid.UUID,
        user_id: uuid.UUID,
        name: str,
        source_label: str = "",
        services: list[str] | None = None,
    ) -> DeployJob:
        job = DeployJob(
            kind=kind,
            project_id=project_id,
            user_id=user_id,
            name=name,
            source_label=source_label,
            services=[
                DeployServiceProgress(name=service_name)
                for service_name in (services or [])
            ],
        )
        async with self._session_factory() as session:
            session.add(self._to_record(job))
            await session.commit()
        return job

    async def get(self, job_id: str) -> DeployJob | None:
        async with self._session_factory() as session:
            record = await session.get(DeployJobRecord, job_id)
            return self._from_record(record) if record else None

    async def _update(
        self, job_id: str, change: Callable[[DeployJobRecord], None]
    ) -> None:
        async with self._session_factory() as session:
            record = (
                await session.execute(
                    select(DeployJobRecord)
                    .where(DeployJobRecord.job_id == job_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if record is None or record.status != "in_progress":
                return
            change(record)
            await session.commit()

    async def set_phase(
        self, job_id: str, phase: str, phase_detail: str | None = None
    ) -> None:
        def change(record: DeployJobRecord) -> None:
            record.phase = phase
            record.phase_detail = phase_detail

        await self._update(job_id, change)

    async def set_services(self, job_id: str, names: list[str]) -> None:
        def change(record: DeployJobRecord) -> None:
            record.services = [{"name": name, "state": "pending"} for name in names]

        await self._update(job_id, change)

    async def set_service_state(
        self, job_id: str, service_name: str, state: str
    ) -> None:
        def change(record: DeployJobRecord) -> None:
            record.services = [
                {**item, "state": state} if item.get("name") == service_name else item
                for item in record.services
            ]

        await self._update(job_id, change)

    async def complete_success(self, job_id: str, result: dict[str, Any]) -> None:
        async with self._session_factory() as session:
            await session.execute(
                update(DeployJobRecord)
                .where(
                    DeployJobRecord.job_id == job_id,
                    DeployJobRecord.status == "in_progress",
                )
                .values(
                    status="succeeded",
                    result=result,
                    finished_at=datetime.now(UTC),
                )
            )
            await session.commit()

    async def complete_failure(self, job_id: str, error: dict[str, Any]) -> None:
        async with self._session_factory() as session:
            await session.execute(
                update(DeployJobRecord)
                .where(
                    DeployJobRecord.job_id == job_id,
                    DeployJobRecord.status == "in_progress",
                )
                .values(
                    status="failed",
                    error=error,
                    finished_at=datetime.now(UTC),
                )
            )
            await session.commit()

    async def renew_heartbeats(self, *, now: datetime | None = None) -> int:
        job_ids = [job_id for job_id, task in self._tasks.items() if not task.done()]
        if not job_ids:
            return 0
        stamp = now or datetime.now(UTC)
        async with self._session_factory() as session:
            result = cast(
                CursorResult,
                await session.execute(
                    update(DeployJobRecord)
                    .where(
                        DeployJobRecord.job_id.in_(job_ids),
                        DeployJobRecord.status == "in_progress",
                    )
                    .values(heartbeat_at=stamp)
                ),
            )
            await session.commit()
            return int(result.rowcount or 0)

    async def active(self, *, project_ids: set[uuid.UUID]) -> list[DeployJob]:
        """Visible jobs for the given projects, sweeping long-expired terminals."""
        now = datetime.now(UTC)
        async with self._session_factory() as session:
            await session.execute(
                delete(DeployJobRecord).where(
                    DeployJobRecord.finished_at.is_not(None),
                    DeployJobRecord.finished_at
                    < now - timedelta(hours=OUTCOME_RETENTION_HOURS),
                )
            )
            rows = (
                await session.execute(
                    select(DeployJobRecord).where(
                        DeployJobRecord.project_id.in_(project_ids),
                        or_(
                            DeployJobRecord.finished_at.is_(None),
                            DeployJobRecord.finished_at
                            >= now - timedelta(seconds=TERMINAL_JOB_TTL),
                        ),
                    )
                )
            ).scalars().all()
            await session.commit()
            return [self._from_record(row) for row in rows]

    def spawn(self, job_id: str, coro: Coroutine[Any, Any, None]) -> None:
        """Run the worker as a detached task; the registry holds the reference."""
        task = asyncio.create_task(coro)
        self._tasks[job_id] = task
        task.add_done_callback(lambda _task: self._tasks.pop(job_id, None))

    async def cancel_all(self) -> None:
        """Best-effort shutdown: cancel in-flight workers."""
        for task in list(self._tasks.values()):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()

    @staticmethod
    def _to_record(job: DeployJob) -> DeployJobRecord:
        return DeployJobRecord(
            job_id=job.job_id,
            kind=job.kind,
            project_id=job.project_id,
            user_id=job.user_id,
            name=job.name,
            source_label=job.source_label,
            status=job.status,
            phase=job.phase,
            phase_detail=job.phase_detail,
            services=[
                {"name": service.name, "state": service.state}
                for service in job.services
            ],
            error=job.error,
            result=job.result,
            created_at=job.created_at,
            finished_at=job.finished_at,
        )

    @staticmethod
    def _from_record(record: DeployJobRecord) -> DeployJob:
        return DeployJob(
            job_id=record.job_id,
            kind=cast(DeployJobKind, record.kind),
            project_id=record.project_id,
            user_id=record.user_id,
            name=record.name,
            source_label=record.source_label,
            status=cast(DeployJobStatus, record.status),
            phase=record.phase,
            phase_detail=record.phase_detail,
            services=[
                DeployServiceProgress(name=item["name"], state=item["state"])
                for item in record.services
            ],
            error=record.error,
            result=record.result,
            created_at=_as_utc(record.created_at),
            finished_at=(
                _as_utc(record.finished_at)
                if record.finished_at is not None
                else None
            ),
        )


async def run_job_heartbeat_loop(
    registry: DeployJobRegistry,
    *,
    interval: float = JOB_HEARTBEAT_INTERVAL_SECONDS,
) -> None:
    while True:
        try:
            await registry.renew_heartbeats()
        except Exception:
            logger.exception("Could not renew deploy job heartbeats")
        await asyncio.sleep(interval)


async def fail_stale_jobs(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
    stale_after_seconds: int = JOB_HEARTBEAT_STALE_SECONDS,
) -> int:
    stamp = now or datetime.now(UTC)
    cutoff = stamp - timedelta(seconds=stale_after_seconds)
    async with session_factory() as session:
        result = cast(
            CursorResult,
            await session.execute(
                update(DeployJobRecord)
                .where(
                    DeployJobRecord.status == "in_progress",
                    DeployJobRecord.heartbeat_at < cutoff,
                )
                .values(
                    status="failed",
                    error=dict(ABANDONED_JOB_ERROR),
                    finished_at=stamp,
                )
            ),
        )
        await session.commit()
        return int(result.rowcount or 0)


async def run_stale_job_sweeper(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    interval: float = STALE_SWEEP_INTERVAL_SECONDS,
) -> None:
    while True:
        try:
            await fail_stale_jobs(session_factory)
        except Exception:
            logger.exception("Could not sweep stale deploy jobs")
        await asyncio.sleep(interval)
