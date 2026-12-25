"""PR preview deploy configuration and TTL garbage collection."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ContainerNotFoundError,
    PreviewSecretForbiddenError,
    RouteNotFoundError,
)
from app.core.github_webhooks import (
    normalize_repo_full_name,
    normalized_repo_expression,
)
from app.core.models import DeployConfig
from app.core.secret_store import parse_secret_reference
from app.db.models import GitHubWebhookDelivery, PreviewDeploy

PREVIEW_CPU_LIMIT_CORES = 0.5
PREVIEW_MEMORY_LIMIT_MB = 512

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreviewResourceRef:
    id: uuid.UUID | None
    container_id: str | None = None
    container_name: str | None = None
    route_host: str | None = None


def preview_deploy_config(
    *, project_id: uuid.UUID, repo_full_name: str, pr_number: int, head_sha: str,
    image: str, env_vars: dict[str, str], ttl_seconds: int,
) -> DeployConfig:
    for key, value in env_vars.items():
        if parse_secret_reference(value) is not None:
            raise PreviewSecretForbiddenError(f"Secret reference in env key {key!r} is not allowed for previews")
    build_id = uuid.uuid4().hex[:8]
    return DeployConfig(
        image=image,
        name=f"pr-{pr_number}-{head_sha[:8]}-{project_id.hex[:8]}-{build_id}",
        env_vars={"PREVIEW": "true", "PREVIEW_PR": str(pr_number), **env_vars},
        cpu_limit=PREVIEW_CPU_LIMIT_CORES,
        memory_limit=PREVIEW_MEMORY_LIMIT_MB,
        public_route=True,
        labels={"PREVIEW": "true", "PREVIEW_REPO": repo_full_name},
    )


async def remove_preview_resources(
    row: PreviewDeploy | PreviewResourceRef, orchestrator, traffic_router,
) -> bool:
    """Remove the container then route for a preview; missing resources are clean."""
    cleanup_ok = True
    if row.container_id:
        try:
            await orchestrator.remove(row.container_id, force=True)
        except ContainerNotFoundError:
            pass
        except Exception:
            logger.exception("Could not remove preview container %s", row.container_id)
            cleanup_ok = False
    if row.container_name or row.route_host:
        try:
            await traffic_router.remove_route(row.container_name or row.route_host)
        except RouteNotFoundError:
            pass
        except Exception:
            logger.exception("Could not remove route for preview %s", row.id)
            cleanup_ok = False
    return cleanup_ok


async def teardown_preview(
    session: AsyncSession, row: PreviewDeploy, orchestrator, traffic_router,
    *, status: str = "closed",
) -> bool:
    """Remove preview resources and mark the row terminal only on success."""
    if await remove_preview_resources(row, orchestrator, traffic_router):
        row.status = status
        row.closed_at = datetime.now(UTC)
        return True
    row.status = "close_pending"
    row.closed_at = None
    return False


async def collect_expired_previews(
    session: AsyncSession, orchestrator, traffic_router,
) -> int:
    now = datetime.now(UTC)
    rows = (await session.execute(
        select(PreviewDeploy)
        .where(
            or_(
                and_(
                    PreviewDeploy.closed_at.is_(None),
                    or_(
                        PreviewDeploy.expires_at <= now,
                        PreviewDeploy.status == "close_pending",
                    ),
                ),
                PreviewDeploy.cleanup_queue.is_not(None),
            )
        )
        .order_by(PreviewDeploy.created_at, PreviewDeploy.id)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )).scalars().all()
    processed = 0
    for row in rows:
        row_processed = False
        queued = list(row.cleanup_queue or [])
        if queued:
            row_processed = True
            remaining_queue: list[dict[str, str | None]] = []
            for entry in queued:
                ref = PreviewResourceRef(
                    id=row.id,
                    container_id=entry.get("container_id"),
                    container_name=entry.get("container_name"),
                    route_host=entry.get("route_host"),
                )
                if not await remove_preview_resources(
                    ref, orchestrator, traffic_router
                ):
                    remaining_queue.append(entry)
            row.cleanup_queue = remaining_queue or None
        candidate = (await session.execute(
            select(PreviewDeploy)
            .where(
                PreviewDeploy.id == row.id,
                PreviewDeploy.closed_at.is_(None),
                or_(
                    PreviewDeploy.expires_at <= now,
                    PreviewDeploy.status == "close_pending",
                ),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if candidate is not None:
            cleanup_ok = await remove_preview_resources(row, orchestrator, traffic_router)
            still_candidate = (await session.execute(
                select(PreviewDeploy)
                .where(
                    PreviewDeploy.id == row.id,
                    PreviewDeploy.closed_at.is_(None),
                    or_(
                        PreviewDeploy.expires_at <= now,
                        PreviewDeploy.status == "close_pending",
                    ),
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )).scalar_one_or_none()
            if still_candidate is not None:
                if cleanup_ok:
                    row.status = "closed" if row.status == "close_pending" else "expired"
                    row.closed_at = datetime.now(UTC)
                else:
                    row.status = "close_pending"
                    row.closed_at = None
                row_processed = True
        if row_processed:
            processed += 1

    pending_receipts = (await session.execute(
        select(GitHubWebhookDelivery)
        .where(
            GitHubWebhookDelivery.event == "pull_request",
            GitHubWebhookDelivery.action == "closed",
            GitHubWebhookDelivery.status == "close_pending",
        )
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )).scalars().all()
    for receipt in pending_receipts:
        repo_full_name = normalize_repo_full_name(receipt.repo_full_name or "")
        remaining = None
        if repo_full_name and receipt.pr_number is not None:
            # Only still-pending rows belong to this close; a reopened preview
            # has a fresh status and must not be closed by an older receipt.
            remaining = (await session.execute(
                select(PreviewDeploy.id)
                .where(
                    normalized_repo_expression(PreviewDeploy.repo_full_name)
                    == repo_full_name,
                    PreviewDeploy.pr_number == receipt.pr_number,
                    PreviewDeploy.status == "close_pending",
                )
                .limit(1)
            )).scalar_one_or_none()
        if remaining is None:
            receipt.status = "closed"
            receipt.error = None
        else:
            receipt.error = "Preview cleanup is still pending"
    await session.commit()
    return processed
