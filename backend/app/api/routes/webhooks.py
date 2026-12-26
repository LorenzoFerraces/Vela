"""Signed GitHub webhook receiver and GitHub App / webhook configuration APIs."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import (
    get_current_user,
    get_db,
    get_db_session_factory,
    get_deploy_jobs,
    get_image_builder,
    get_orchestrator,
    get_traffic_router,
    require_admin,
)
from app.api.routes.containers import _run_container_deploy_worker
from app.api.routes.deploys import spawn_deploy_worker
from app.api.schemas import (
    GitHubAppConfigGet,
    GitHubAppConfigSet,
    GitHubAppInstallationLinkGet,
    GitHubAppInstallationLinkSet,
    GitHubWebhookConfigGet,
    GitHubWebhookConfigSet,
    GitHubWebhookDeliveryEntry,
    RunFromSourceRequest,
)
from app.core.auth.enums import UserRole
from app.core.build.default_image_builder import DefaultImageBuilder
from app.core.containers.orchestrator import ContainerOrchestrator
from app.core.deploy.jobs import DeployJobRegistry
from app.core.exceptions import (
    GitHubAppNotConfiguredError,
    TeamComputeQuotaExceededError,
    TeamStorageQuotaExceededError,
    WebhookSignatureError,
)
from app.core.github_app import (
    installation_token,
    verify_github_signature,
    verify_installation_target,
)
from app.core.github_webhooks import (
    ensure_webhook_claim_available,
    normalize_repo_full_name,
    normalized_repo_expression,
    resolve_webhook_config,
    verify_webhook_repo_claim,
)
from app.core.models import DeployConfig
from app.core.previews import (
    PreviewResourceRef,
    preview_deploy_config,
    remove_preview_resources,
    teardown_preview,
)
from app.core.projects.repository import require_owner
from app.core.quotas import (
    enforce_team_compute_capacity,
    enforce_team_storage_capacity,
)
from app.core.security.secrets import decrypt_secret, encrypt_secret
from app.core.traffic.traffic_router import TrafficRouter
from app.db.models import (
    GitHubAppInstall,
    GitHubAppInstallationId,
    GitHubWebhookConfig,
    GitHubWebhookDelivery,
    PreviewDeploy,
    User,
)

router = APIRouter()
logger = logging.getLogger(__name__)
PRE_SCHEDULE_CLEANUP_FAILURE = "pre_schedule_cleanup_failure"


async def _commit_delivery_once(
    session: AsyncSession, delivery: GitHubWebhookDelivery
) -> bool:
    """Commit a delivery receipt, treating only a delivery-id race as duplicate."""
    delivery_id = delivery.delivery_id
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        existing = (await session.execute(
            select(GitHubWebhookDelivery.id).where(
                GitHubWebhookDelivery.delivery_id == delivery_id
            )
        )).scalar_one_or_none()
        if existing is None:
            raise
        return False
    return True


@router.post("/webhooks/github", response_model=None)
async def github_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    session: Annotated[AsyncSession, Depends(get_db)],
    registry: Annotated[DeployJobRegistry, Depends(get_deploy_jobs)],
    session_factory: Annotated[
        async_sessionmaker[AsyncSession], Depends(get_db_session_factory)
    ],
    orchestrator: Annotated[ContainerOrchestrator, Depends(get_orchestrator)],
    traffic_router: Annotated[TrafficRouter, Depends(get_traffic_router)],
    image_builder: Annotated[DefaultImageBuilder, Depends(get_image_builder)],
) -> dict[str, str] | JSONResponse:
    """Verify the HMAC, resolve the project and accept configured push / PR events."""
    payload = await request.body()
    delivery_id = request.headers.get("X-GitHub-Delivery", "")
    signature = request.headers.get("X-Hub-Signature-256")
    event = request.headers.get("X-GitHub-Event", "")
    install = (await session.execute(select(GitHubAppInstall))).scalar_one_or_none()
    if install is None:
        raise GitHubAppNotConfiguredError("GitHub App is not configured")
    if not verify_github_signature(
        payload, decrypt_secret(install.webhook_secret_encrypted), signature
    ):
        raise WebhookSignatureError("Invalid webhook signature")
    if not verify_installation_target(
        request.headers.get("X-GitHub-Hook-Installation-Target-Type"),
        request.headers.get("X-GitHub-Hook-Installation-Target-ID"),
        install.app_id,
    ):
        raise HTTPException(
            status_code=400,
            detail="Webhook target does not match this GitHub App",
        )

    body = json.loads(payload)
    if event == "pull_request" and body.get("action") == "closed":
        return await _handle_closed_pull_request(
            session, install, body, delivery_id, orchestrator, traffic_router
        )
    resolved = await resolve_webhook_config(session, install, body)
    if resolved is None:
        return {"status": "ignored"}
    config = resolved.config
    project_id = config.project_id
    repo_full_name = normalize_repo_full_name(config.repo_full_name)

    raw_ref = str(body.get("ref") or "")
    if event == "push" and not raw_ref.startswith("refs/heads/"):
        return {"status": "ignored"}
    branch = raw_ref.removeprefix("refs/heads/")
    if event != "pull_request" and config.branch_filters and branch not in config.branch_filters:
        return {"status": "ignored"}

    pull_request = body.get("pull_request") or {}
    pr_number = pull_request.get("number") if isinstance(pull_request.get("number"), int) else None
    head = pull_request.get("head") or {}
    head_sha = str(head.get("sha") or "")
    is_fork = bool(((head.get("repo") or {}).get("fork", False)))
    action = body.get("action")
    preview_action = (
        event == "pull_request" and config.preview_enabled and pr_number is not None
        and action in {"opened", "synchronize", "reopened"}
    )
    push_action = event == "push" and config.enabled

    existing = (
        await session.execute(
            select(GitHubWebhookDelivery).where(
                GitHubWebhookDelivery.delivery_id == delivery_id
            )
        )
    ).scalar_one_or_none()
    retrying = (
        existing is not None
        and existing.status == PRE_SCHEDULE_CLEANUP_FAILURE
        and preview_action
        and existing.event == event
        and existing.action == action
        and existing.project_id == project_id
        and normalize_repo_full_name(existing.repo_full_name or "") == repo_full_name
        and existing.pr_number == pr_number
        and existing.is_fork == is_fork
        and (existing.branch or "") == head_sha
    )
    if existing is not None and not retrying:
        return {"status": "duplicate"}

    # Mint before recording the delivery: a transient failure must not leave a
    # committed delivery that dedups away GitHub's retry.
    token: str | None = None
    if preview_action or push_action:
        try:
            token = await installation_token(
                session,
                project_id,
                installation_id=resolved.installation_id,
            )
        except Exception as exc:  # noqa: BLE001 — deliberate boundary: any mint failure becomes a retryable 503, no exception escapes the receiver
            logger.warning("Installation token unavailable for %s: %s", delivery_id, exc)
            # A mapping race (resolve succeeded, mint says NotConfigured) is
            # retryable: redelivery re-resolves under the new link. Never mark
            # a healthy preview failed over a transient relink.
            if existing is None and not isinstance(exc, GitHubAppNotConfiguredError):
                await _fail_existing_preview(
                    session, project_id, repo_full_name, pr_number, exc,
                    orchestrator, traffic_router,
                )
            # No delivery row exists yet: a 5xx allows an explicit GitHub
            # redelivery without a committed delivery deduping the retry away.
            return JSONResponse(
                status_code=503,
                content={"status": "failed", "detail": "GitHub token unavailable"},
            )

    if retrying:
        assert existing is not None
        assert pr_number is not None
        claimed = await _claim_pre_schedule_retry(
            session,
            existing.id,
            project_id=project_id,
            repo_full_name=repo_full_name,
            pr_number=pr_number,
            action=action,
            head_sha=head_sha,
            is_fork=is_fork,
        )
        if claimed is None:
            return {"status": "duplicate"}
        delivery = claimed
    else:
        delivery = GitHubWebhookDelivery(
            delivery_id=delivery_id,
            project_id=project_id,
            repo_full_name=repo_full_name,
            event=event,
            action=action,
            branch=head_sha if preview_action else branch,
            pr_number=pr_number,
            is_fork=is_fork,
            status="received",
        )
        session.add(delivery)
        # The unique delivery_id constraint backstops the check above: a racing
        # duplicate loses the insert, so report it as a duplicate instead of 500.
        if not await _commit_delivery_once(session, delivery):
            return {"status": "duplicate"}

    if preview_action:
        assert pr_number is not None
        if not await _enqueue_preview(
            session, background_tasks, registry, session_factory,
            orchestrator, traffic_router, image_builder, config, project_id,
            repo_full_name, pr_number, pull_request, delivery, token,
        ):
            return {"status": "failed"}
    elif push_action and not await _enqueue_push_deploy(
        session, background_tasks, registry, session_factory,
        orchestrator, traffic_router, image_builder, config, project_id,
        repo_full_name, body, delivery, token,
    ):
        return {"status": "failed"}
    return {"status": "received"}


async def _handle_closed_pull_request(
    session: AsyncSession,
    install: GitHubAppInstall,
    body: dict,
    delivery_id: str,
    orchestrator: ContainerOrchestrator,
    traffic_router: TrafficRouter,
) -> dict[str, str]:
    """Retain a close receipt and tear down matching previews across projects."""
    existing = (await session.execute(
        select(GitHubWebhookDelivery.id).where(
            GitHubWebhookDelivery.delivery_id == delivery_id
        )
    )).scalar_one_or_none()
    if existing is not None:
        return {"status": "duplicate"}

    resolved = await resolve_webhook_config(session, install, body)
    repository = body.get("repository")
    raw_repo = repository.get("full_name") if isinstance(repository, dict) else None
    repo_full_name = (
        normalize_repo_full_name(raw_repo) if isinstance(raw_repo, str) else ""
    )
    pull_request = body.get("pull_request") or {}
    pr_number = (
        pull_request.get("number")
        if isinstance(pull_request.get("number"), int)
        else None
    )
    matched: list[PreviewDeploy] = []
    if repo_full_name and pr_number is not None:
        matched = list((await session.execute(
            select(PreviewDeploy)
            .where(
                normalized_repo_expression(PreviewDeploy.repo_full_name)
                == repo_full_name,
                PreviewDeploy.pr_number == pr_number,
                PreviewDeploy.closed_at.is_(None),
            )
            .order_by(PreviewDeploy.created_at, PreviewDeploy.id)
            .with_for_update()
        )).scalars().all())

    for row in matched:
        row.status = "close_pending"
        row.closed_at = None
    resolved_project_id = (
        resolved.config.project_id if resolved is not None else None
    )
    receipt_project_id = (
        matched[0].project_id if matched else resolved_project_id
    )
    head = pull_request.get("head") or {}
    delivery = GitHubWebhookDelivery(
        delivery_id=delivery_id,
        project_id=receipt_project_id,
        repo_full_name=repo_full_name or None,
        event="pull_request",
        action="closed",
        branch=None,
        pr_number=pr_number,
        is_fork=bool(((head.get("repo") or {}).get("fork", False))),
        status="close_pending",
    )
    session.add(delivery)
    if not await _commit_delivery_once(session, delivery):
        return {"status": "duplicate"}

    pending_rows: list[PreviewDeploy] = []
    if matched:
        # Re-lock after the receipt commit: a reopen may have reset a row while
        # the close was between its commit and its side effects.
        pending_rows = list((await session.execute(
            select(PreviewDeploy)
            .where(
                PreviewDeploy.id.in_([row.id for row in matched]),
                PreviewDeploy.status == "close_pending",
                PreviewDeploy.closed_at.is_(None),
            )
            .order_by(PreviewDeploy.created_at, PreviewDeploy.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )).scalars().all())
    cleanup_ok = True
    errors: list[str] = []
    for row in pending_rows:
        if not await teardown_preview(
            session, row, orchestrator, traffic_router, status="closed"
        ):
            cleanup_ok = False
            errors.append(f"Preview {row.id} cleanup pending")
    if not cleanup_ok:
        delivery.status = "close_pending"
        delivery.error = "; ".join(errors)
        await session.commit()
        return {"status": "failed"}
    delivery.status = "closed"
    delivery.error = None
    await session.commit()
    if not matched and resolved_project_id is None:
        return {"status": "ignored"}
    return {"status": "received"}


async def _lock_matching_preview_rows(
    session: AsyncSession,
    project_id: uuid.UUID,
    repo_full_name: str,
    pr_number: int,
) -> list[PreviewDeploy]:
    """Load all normalized matches deterministically and lock them for reconciliation."""
    return list((await session.execute(
        select(PreviewDeploy)
        .where(
            PreviewDeploy.project_id == project_id,
            normalized_repo_expression(PreviewDeploy.repo_full_name)
            == normalize_repo_full_name(repo_full_name),
            PreviewDeploy.pr_number == pr_number,
        )
        .order_by(PreviewDeploy.created_at, PreviewDeploy.id)
        .with_for_update()
    )).scalars().all())


async def _claim_pre_schedule_retry(
    session: AsyncSession,
    existing_id: uuid.UUID,
    *,
    project_id: uuid.UUID,
    repo_full_name: str,
    pr_number: int,
    action: str | None,
    head_sha: str | None = None,
    is_fork: bool | None = None,
) -> GitHubWebhookDelivery | None:
    """Atomically claim a persisted pre-schedule cleanup failure for one retry."""
    existing = (await session.execute(
        select(GitHubWebhookDelivery)
        .where(GitHubWebhookDelivery.id == existing_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if existing is None or existing.status != PRE_SCHEDULE_CLEANUP_FAILURE:
        return None
    if (
        existing.event != "pull_request"
        or existing.project_id != project_id
        or existing.pr_number != pr_number
        or existing.action != action
    ):
        return None
    normalized_repo = normalize_repo_full_name(repo_full_name)
    if normalize_repo_full_name(existing.repo_full_name or "") != normalized_repo:
        return None
    if head_sha is not None and (existing.branch or "") != head_sha:
        return None
    if is_fork is not None and existing.is_fork != is_fork:
        return None
    await _lock_matching_preview_rows(session, project_id, repo_full_name, pr_number)
    newer = (await session.execute(
        select(GitHubWebhookDelivery.id).where(
            GitHubWebhookDelivery.id != existing.id,
            GitHubWebhookDelivery.project_id == project_id,
            normalized_repo_expression(GitHubWebhookDelivery.repo_full_name)  # type: ignore[arg-type]
            == normalized_repo,
            GitHubWebhookDelivery.pr_number == pr_number,
            GitHubWebhookDelivery.event == "pull_request",
            GitHubWebhookDelivery.action.in_(("opened", "synchronize", "reopened")),
            or_(
                GitHubWebhookDelivery.received_at > existing.received_at,
                and_(
                    GitHubWebhookDelivery.received_at == existing.received_at,
                    GitHubWebhookDelivery.id > existing.id,
                ),
            ),
        ).limit(1)
    )).scalar_one_or_none()
    if newer is not None:
        return None
    closed = (await session.execute(
        select(GitHubWebhookDelivery.id).where(
            GitHubWebhookDelivery.id != existing.id,
            GitHubWebhookDelivery.event == "pull_request",
            GitHubWebhookDelivery.action == "closed",
            normalized_repo_expression(GitHubWebhookDelivery.repo_full_name)  # type: ignore[arg-type]
            == normalized_repo,
            GitHubWebhookDelivery.pr_number == pr_number,
            or_(
                GitHubWebhookDelivery.received_at > existing.received_at,
                and_(
                    GitHubWebhookDelivery.received_at == existing.received_at,
                    GitHubWebhookDelivery.id > existing.id,
                ),
            ),
        ).limit(1)
    )).scalar_one_or_none()
    if closed is not None:
        return None
    claimed = await session.execute(
        update(GitHubWebhookDelivery)
        .where(
            GitHubWebhookDelivery.id == existing.id,
            GitHubWebhookDelivery.status == PRE_SCHEDULE_CLEANUP_FAILURE,
        )
        .values(status="received", error=None)
        .execution_options(synchronize_session=False)
    )
    if getattr(claimed, "rowcount", 0) != 1:
        return None
    existing.status = "received"
    existing.error = None
    return existing


def _select_preview_target(
    rows: list[PreviewDeploy], repo_full_name: str
) -> PreviewDeploy | None:
    """Prefer the exact normalized row, then the first open row, without touching history."""
    normalized = normalize_repo_full_name(repo_full_name)
    for row in rows:
        if row.repo_full_name == normalized:
            return row
    for row in rows:
        if row.closed_at is None:
            return row
    return rows[0] if rows else None


async def _teardown_superseded_previews(
    session: AsyncSession,
    rows: list[PreviewDeploy],
    target: PreviewDeploy | None,
    orchestrator: ContainerOrchestrator,
    traffic_router: TrafficRouter,
) -> bool:
    """Clean only other open legacy rows, leaving closed history untouched."""
    cleanup_ok = True
    for row in rows:
        if (target is not None and row.id == target.id) or row.closed_at is not None:
            continue
        if not await teardown_preview(session, row, orchestrator, traffic_router):
            cleanup_ok = False
    return cleanup_ok


async def _fail_existing_preview(
    session: AsyncSession, project_id: uuid.UUID, repo_full_name: str,
    pr_number: int | None, error: Exception,
    orchestrator: ContainerOrchestrator, traffic_router: TrafficRouter,
) -> None:
    """Best-effort status update for an active preview on a transient failure."""
    if pr_number is None:
        return
    rows = await _lock_matching_preview_rows(
        session, project_id, repo_full_name, pr_number
    )
    eligible = [
        row for row in rows
        if row.closed_at is None and row.status != "close_pending"
    ]
    if not eligible:
        return
    target = _select_preview_target(eligible, repo_full_name)
    assert target is not None
    await _teardown_superseded_previews(
        session, eligible, target, orchestrator, traffic_router
    )
    normalized = normalize_repo_full_name(repo_full_name)
    if not any(
        row.id != target.id and row.repo_full_name == normalized
        for row in rows
    ):
        target.repo_full_name = normalized
    target.status = "failed"
    await session.commit()


async def _enqueue_preview(
    session: AsyncSession,
    background_tasks: BackgroundTasks,
    registry: DeployJobRegistry,
    session_factory: async_sessionmaker[AsyncSession],
    orchestrator: ContainerOrchestrator,
    traffic_router: TrafficRouter,
    image_builder: DefaultImageBuilder,
    config: GitHubWebhookConfig,
    project_id: uuid.UUID,
    repo_full_name: str,
    pr_number: int,
    pull_request: dict,
    delivery: GitHubWebhookDelivery,
    token: str | None,
) -> bool:
    """Upsert the preview row and deploy the PR head through the source worker."""
    repo_full_name = normalize_repo_full_name(repo_full_name)
    head = pull_request.get("head") or {}
    head_sha = str(head.get("sha") or "")
    clone_url = str((head.get("repo") or {}).get("clone_url") or "")
    if not clone_url or config.created_by_user_id is None:
        await session.commit()
        return True

    preview_config = preview_deploy_config(
        project_id=project_id,
        repo_full_name=repo_full_name,
        pr_number=pr_number,
        head_sha=head_sha,
        image=clone_url,
        env_vars={},
        ttl_seconds=config.preview_ttl_seconds,
    )
    expected_name = preview_config.name or f"pr-{pr_number}"
    now = datetime.now(UTC)
    expires_at = now + timedelta(seconds=config.preview_ttl_seconds)
    rows = await _lock_matching_preview_rows(
        session, project_id, repo_full_name, pr_number
    )
    row = _select_preview_target(rows, repo_full_name)
    cleanup_ok = True
    if row is not None:
        if not await teardown_preview(session, row, orchestrator, traffic_router):
            cleanup_ok = False
    if not await _teardown_superseded_previews(
        session, rows, row, orchestrator, traffic_router
    ):
        cleanup_ok = False
    if not cleanup_ok:
        delivery.status = PRE_SCHEDULE_CLEANUP_FAILURE
        delivery.error = "Preview cleanup is still pending"
        await session.commit()
        return False
    if row is None:
        row = PreviewDeploy(
            project_id=project_id, repo_full_name=repo_full_name,
            pr_number=pr_number, head_sha=head_sha, container_name=expected_name,
            expires_at=expires_at, status="pending",
        )
        session.add(row)
    else:
        row.repo_full_name = repo_full_name
        row.head_sha = head_sha
        row.expires_at = expires_at
        row.status = "pending"
        row.closed_at = None
        row.container_id = None
        row.container_name = expected_name
        row.route_host = None
        row.public_url = None

    try:
        await enforce_team_compute_capacity(
            session, orchestrator, project_id, pending=preview_config
        )
        await enforce_team_storage_capacity(session, orchestrator, project_id)
    except (TeamComputeQuotaExceededError, TeamStorageQuotaExceededError) as exc:
        logger.warning(
            "Preview quota gate rejected PR %s #%s: %s", repo_full_name, pr_number, exc
        )
        row.status = "failed"
        delivery.status = "failed"
        delivery.error = str(exc)
        await session.commit()
        return False
    await session.commit()
    assert token is not None

    run_body = RunFromSourceRequest(
        source_kind="git",
        git_url=clone_url,
        git_branch=head_sha,
        container_name=preview_config.name,
        container_port=80,
        public_route=True,
        env_vars=preview_config.env_vars,
        cpu_limit=preview_config.cpu_limit,
        memory_limit=preview_config.memory_limit,
        project_id=project_id,
    )
    job = await registry.create(
        kind="container",
        project_id=project_id,
        user_id=config.created_by_user_id,
        name=preview_config.name or f"pr-{pr_number}",
        source_label=repo_full_name,
    )
    background_tasks.add_task(
        spawn_deploy_worker,
        registry,
        job.job_id,
        _run_preview_worker,
        registry,
        job.job_id,
        session_factory,
        run_body,
        project_id,
        [],
        config.created_by_user_id,
        orchestrator,
        traffic_router,
        image_builder,
        token,
        "pr-",
        row.id,
    )
    return True


async def _run_preview_worker(
    registry: DeployJobRegistry,
    job_id: str,
    session_factory: async_sessionmaker[AsyncSession],
    body: RunFromSourceRequest,
    project_id: uuid.UUID,
    resolved_volumes: list,
    user_id: uuid.UUID,
    orchestrator: ContainerOrchestrator,
    traffic_router: TrafficRouter,
    image_builder: DefaultImageBuilder,
    access_token: str,
    route_label_prefix: str,
    preview_id: uuid.UUID,
) -> None:
    """Run the shared source worker, then mirror its outcome onto the preview row."""
    await _run_container_deploy_worker(
        registry, job_id, session_factory, body, project_id, resolved_volumes,
        user_id, orchestrator, traffic_router, image_builder,
        access_token, route_label_prefix,
    )
    job = await registry.get(job_id)
    async with session_factory() as session:
        row = (await session.execute(
            select(PreviewDeploy)
            .where(PreviewDeploy.id == preview_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if row is None:
            return
        expected_head_sha = str(body.git_branch or "")
        expected_name = str(body.container_name or "")
        owns_row = (
            (not expected_head_sha or row.head_sha == expected_head_sha)
            and (not expected_name or row.container_name == expected_name)
        )
        if job is not None and job.status == "succeeded":
            result = job.result or {}
            container = result.get("container") or {}
            container_id = container.get("id")
            container_name = container.get("name")
            if not owns_row:
                # A newer build owns this row; remove only this build's
                # landed resources and leave the new build untouched.
                landed = PreviewResourceRef(
                    id=preview_id,
                    container_id=container_id,
                    container_name=container_name,
                    route_host=None,
                )
                cleanup_ok = await remove_preview_resources(
                    landed, orchestrator, traffic_router
                )
                if not cleanup_ok and (container_id or container_name):
                    queue = list(row.cleanup_queue or [])
                    queue.append({
                        "container_id": container_id,
                        "container_name": container_name,
                        "route_host": None,
                    })
                    row.cleanup_queue = queue
                await session.commit()
                return
            row.container_id = container_id
            row.container_name = container_name
            if row.closed_at is not None or row.status == "close_pending":
                # Closed mid-build (TTL/PR close): tear down what just landed.
                # Failed removal stays close_pending with no closed_at for GC.
                terminal_status = (
                    row.status
                    if row.closed_at is not None and row.status in {"closed", "expired"}
                    else "closed"
                )
                closed_at = row.closed_at
                if await teardown_preview(
                    session, row, orchestrator, traffic_router,
                    status=terminal_status,
                ) and closed_at is not None:
                    row.closed_at = closed_at
                await session.commit()
                return
            row.public_url = result.get("public_url")
            row.status = "deployed"
        elif owns_row and row.closed_at is None and row.status != "close_pending":
            row.status = "failed"
        await session.commit()


async def _enqueue_push_deploy(
    session: AsyncSession,
    background_tasks: BackgroundTasks,
    registry: DeployJobRegistry,
    session_factory: async_sessionmaker[AsyncSession],
    orchestrator: ContainerOrchestrator,
    traffic_router: TrafficRouter,
    image_builder: DefaultImageBuilder,
    config: GitHubWebhookConfig,
    project_id: uuid.UUID,
    repo_full_name: str,
    body: dict,
    delivery: GitHubWebhookDelivery,
    token: str | None,
) -> bool:
    """Enqueue a production deploy of the pushed ref through the source worker."""
    clone_url = str((body.get("repository") or {}).get("clone_url") or "")
    head_sha = str(body.get("after") or "")
    if not clone_url or config.created_by_user_id is None:
        return True

    try:
        await enforce_team_compute_capacity(
            session, orchestrator, project_id,
            pending=DeployConfig(image="pending"),
        )
        await enforce_team_storage_capacity(session, orchestrator, project_id)
    except (TeamComputeQuotaExceededError, TeamStorageQuotaExceededError) as exc:
        logger.warning("Push quota gate rejected %s: %s", repo_full_name, exc)
        delivery.status = "failed"
        delivery.error = str(exc)
        await session.commit()
        return False

    run_body = RunFromSourceRequest(
        source_kind="git",
        git_url=clone_url,
        git_branch=head_sha,
        container_port=80,
        env_vars={},
        project_id=project_id,
    )
    job = await registry.create(
        kind="container",
        project_id=project_id,
        user_id=config.created_by_user_id,
        name=repo_full_name,
        source_label=clone_url,
    )
    background_tasks.add_task(
        spawn_deploy_worker,
        registry,
        job.job_id,
        _run_push_deploy_worker,
        registry,
        job.job_id,
        session_factory,
        run_body,
        project_id,
        [],
        config.created_by_user_id,
        orchestrator,
        traffic_router,
        image_builder,
        token,
        None,
        delivery.id,
    )
    return True


async def _run_push_deploy_worker(
    registry: DeployJobRegistry,
    job_id: str,
    session_factory: async_sessionmaker[AsyncSession],
    body: RunFromSourceRequest,
    project_id: uuid.UUID,
    resolved_volumes: list,
    user_id: uuid.UUID,
    orchestrator: ContainerOrchestrator,
    traffic_router: TrafficRouter,
    image_builder: DefaultImageBuilder,
    access_token: str,
    route_label_prefix: str | None,
    delivery_id: uuid.UUID,
) -> None:
    """Deploy the pushed source, then mirror the job outcome onto the delivery."""
    await _run_container_deploy_worker(
        registry, job_id, session_factory, body, project_id, resolved_volumes,
        user_id, orchestrator, traffic_router, image_builder,
        access_token, route_label_prefix,
    )
    job = await registry.get(job_id)
    async with session_factory() as session:
        delivery = await session.get(GitHubWebhookDelivery, delivery_id)
        if delivery is None:
            return
        if job is not None and job.status == "succeeded":
            delivery.status = "deployed"
        else:
            delivery.status = "failed"
            if job is not None and job.error:
                delivery.error = str(job.error)
        await session.commit()


def _app_config(install: GitHubAppInstall | None) -> GitHubAppConfigGet:
    if install is None:
        return GitHubAppConfigGet(
            configured=False,
            app_id=None,
            slug=None,
            has_private_key=False,
            has_webhook_secret=False,
            connected_at=None,
        )
    return GitHubAppConfigGet(
        configured=True,
        app_id=install.app_id,
        slug=install.slug,
        has_private_key=bool(install.private_key_encrypted),
        has_webhook_secret=bool(install.webhook_secret_encrypted),
        connected_at=install.connected_at,
    )


@router.get("/api/settings/github-app", response_model=GitHubAppConfigGet)
async def get_github_app_config(
    _: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> GitHubAppConfigGet:
    """Return GitHub App metadata; secrets are never included."""
    install = (await session.execute(select(GitHubAppInstall))).scalar_one_or_none()
    return _app_config(install)


@router.put("/api/settings/github-app", response_model=GitHubAppConfigGet)
async def put_github_app_config(
    body: GitHubAppConfigSet,
    _: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> GitHubAppConfigGet:
    """Store the App credentials encrypted at rest and return metadata only."""
    install = (await session.execute(select(GitHubAppInstall))).scalar_one_or_none()
    now = datetime.now(UTC)
    if install is None:
        install = GitHubAppInstall(connected_at=now)
    install.app_id = body.app_id
    install.slug = body.slug
    install.private_key_encrypted = encrypt_secret(body.private_key)
    install.webhook_secret_encrypted = encrypt_secret(body.webhook_secret)
    install.updated_at = now
    session.add(install)
    result = _app_config(install)
    await session.commit()
    return result


async def _project_mapping(
    session: AsyncSession, project_id: uuid.UUID
) -> GitHubAppInstallationId | None:
    return (
        await session.execute(
            select(GitHubAppInstallationId).where(
                GitHubAppInstallationId.project_id == project_id
            )
        )
    ).scalar_one_or_none()


def _project_config(
    project_id: uuid.UUID,
    row: GitHubWebhookConfig | None,
    mapping: GitHubAppInstallationId | None = None,
) -> GitHubWebhookConfigGet:
    return GitHubWebhookConfigGet(
        project_id=project_id,
        repo_full_name=row.repo_full_name if row is not None else None,
        enabled=row.enabled if row is not None else False,
        branch_filters=list(row.branch_filters) if row is not None else [],
        preview_enabled=row.preview_enabled if row is not None else False,
        preview_ttl_seconds=row.preview_ttl_seconds if row is not None else 3600,
        installation_id=mapping.installation_id if mapping is not None else None,
        account_login=mapping.account_login if mapping is not None else None,
    )


async def _require_owner_or_admin(
    session: AsyncSession, project_id: uuid.UUID, user: User
) -> None:
    if user.role != UserRole.ADMIN:
        await require_owner(session, project_id=project_id, user_id=user.id)


async def _locked_install(session: AsyncSession) -> GitHubAppInstall | None:
    """Serialize routing-setting writes across projects via the App singleton."""
    return (
        await session.execute(select(GitHubAppInstall).with_for_update())
    ).scalar_one_or_none()


@router.get(
    "/api/projects/{project_id}/github-webhook", response_model=GitHubWebhookConfigGet
)
async def get_project_webhook_config(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> GitHubWebhookConfigGet:
    await _require_owner_or_admin(session, project_id, current_user)
    row = await session.get(GitHubWebhookConfig, project_id)
    mapping = await _project_mapping(session, project_id)
    return _project_config(project_id, row, mapping)


@router.put(
    "/api/projects/{project_id}/github-webhook", response_model=GitHubWebhookConfigGet
)
async def put_project_webhook_config(
    project_id: uuid.UUID,
    body: GitHubWebhookConfigSet,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> GitHubWebhookConfigGet:
    """Save project webhook settings and its installation link atomically."""
    await _require_owner_or_admin(session, project_id, current_user)
    install = await _locked_install(session)
    row = await session.get(GitHubWebhookConfig, project_id)
    if row is None:
        row = GitHubWebhookConfig(project_id=project_id)
    mapping = await _project_mapping(session, project_id)
    if "installation_id" in body.model_fields_set:
        new_installation_id = (body.installation_id or "").strip()
        if new_installation_id == "":
            if mapping is not None:
                await session.delete(mapping)
            mapping = None
        else:
            if install is None:
                raise GitHubAppNotConfiguredError("GitHub App is not configured")
            changed = mapping is None or mapping.installation_id != new_installation_id
            if mapping is None:
                mapping = GitHubAppInstallationId(
                    app_install_id=install.id, project_id=project_id
                )
            else:
                mapping.app_install_id = install.id
            mapping.installation_id = new_installation_id
            if "account_login" in body.model_fields_set or changed:
                mapping.account_login = body.account_login
            session.add(mapping)

    row.repo_full_name = normalize_repo_full_name(body.repo_full_name)
    row.enabled = body.enabled
    row.branch_filters = list(body.branch_filters)
    row.preview_enabled = body.preview_enabled
    row.preview_ttl_seconds = body.preview_ttl_seconds
    row.created_by_user_id = current_user.id
    session.add(row)
    if row.enabled and mapping is not None:
        await ensure_webhook_claim_available(
            session,
            app_install_id=mapping.app_install_id,
            project_id=project_id,
            repo_full_name=row.repo_full_name,
            installation_id=mapping.installation_id,
        )
        await verify_webhook_repo_claim(
            session,
            user=current_user,
            project_id=project_id,
            installation_id=mapping.installation_id,
            repo_full_name=row.repo_full_name,
        )
    result = _project_config(project_id, row, mapping)
    await session.commit()
    return result


@router.put(
    "/api/projects/{project_id}/github-webhook/installation",
    response_model=GitHubAppInstallationLinkGet,
)
async def put_project_github_installation(
    project_id: uuid.UUID,
    body: GitHubAppInstallationLinkSet,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> GitHubAppInstallationLinkGet:
    """Link the GitHub App installation that mints tokens for a project's webhooks."""
    await _require_owner_or_admin(session, project_id, current_user)
    install = await _locked_install(session)
    if install is None:
        raise GitHubAppNotConfiguredError("GitHub App is not configured")
    mapping = await _project_mapping(session, project_id)
    if mapping is None:
        mapping = GitHubAppInstallationId(
            app_install_id=install.id, project_id=project_id
        )
    mapping.installation_id = body.installation_id.strip()
    mapping.account_login = body.account_login
    # Added before verification so the claim check can mint against the
    # pending mapping (autoflush makes it visible to its lookup).
    session.add(mapping)
    row = await session.get(GitHubWebhookConfig, project_id)
    if row is not None and row.enabled:
        await ensure_webhook_claim_available(
            session,
            app_install_id=mapping.app_install_id,
            project_id=project_id,
            repo_full_name=row.repo_full_name,
            installation_id=mapping.installation_id,
        )
        await verify_webhook_repo_claim(
            session,
            user=current_user,
            project_id=project_id,
            installation_id=mapping.installation_id,
            repo_full_name=row.repo_full_name,
        )
    result = GitHubAppInstallationLinkGet(
        project_id=project_id,
        installation_id=mapping.installation_id,
        account_login=mapping.account_login,
    )
    await session.commit()
    return result


@router.get(
    "/api/projects/{project_id}/github-webhook/deliveries",
    response_model=list[GitHubWebhookDeliveryEntry],
)
async def get_project_webhook_deliveries(
    project_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> list[GitHubWebhookDeliveryEntry]:
    await _require_owner_or_admin(session, project_id, current_user)
    rows = (
        await session.execute(
            select(GitHubWebhookDelivery)
            .where(GitHubWebhookDelivery.project_id == project_id)
            .order_by(GitHubWebhookDelivery.received_at.desc())
            .limit(50)
        )
    ).scalars().all()
    return [GitHubWebhookDeliveryEntry.model_validate(row) for row in rows]
