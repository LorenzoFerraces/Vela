"""F10 — PR preview deploys, TTL GC and the preview secret guard."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from app.core.exceptions import (
    ContainerNotFoundError,
    PreviewSecretForbiddenError,
    RouteNotFoundError,
    TeamComputeQuotaExceededError,
    TeamStorageQuotaExceededError,
)
from app.core.previews import collect_expired_previews, preview_deploy_config
from app.db.models import (
    GitHubAppInstall,
    GitHubAppInstallationId,
    GitHubWebhookConfig,
    GitHubWebhookDelivery,
    PreviewDeploy,
    User,
)

WEBHOOK_SECRET = "preview-hook-secret"


def _headers(payload: dict, event: str, delivery_id: str) -> dict[str, str]:
    body = json.dumps(payload, separators=(",", ":")).encode()
    digest = hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return {
        "X-Hub-Signature-256": f"sha256={digest}",
        "X-GitHub-Delivery": delivery_id,
        "X-GitHub-Event": event,
        "content-type": "application/json",
    }


def _stub_preview_worker(monkeypatch) -> dict[str, object]:
    """Capture the worker invoked by the webhook without running a real build."""
    captured: dict[str, Any] = {}

    async def fake_token(session, project_id, **kwargs) -> str:
        return "inst-token-xyz"

    async def fake_spawn(registry, job_id, worker, *worker_args) -> None:
        captured["worker"] = worker
        captured["args"] = worker_args
        captured["spawn_count"] = int(captured.get("spawn_count", 0)) + 1

    monkeypatch.setattr("app.api.routes.webhooks.installation_token", fake_token)
    monkeypatch.setattr("app.api.routes.webhooks.spawn_deploy_worker", fake_spawn)
    return captured


def _seed_webhook(
    db_session_factory, project_id, user_id, *, linked: bool = True
) -> None:
    from app.core.security.secrets import encrypt_secret

    async def seed() -> None:
        async with db_session_factory() as session:
            install = GitHubAppInstall(
                app_id="123", private_key_encrypted=encrypt_secret("pem"),
                webhook_secret_encrypted=encrypt_secret(WEBHOOK_SECRET),
            )
            session.add(install)
            await session.flush()
            if linked:
                session.add(
                    GitHubAppInstallationId(
                        app_install_id=install.id,
                        project_id=project_id,
                        installation_id="987",
                    )
                )
            session.add(
                GitHubWebhookConfig(
                    project_id=project_id, repo_full_name="org/repo", enabled=True,
                    branch_filters=[], preview_enabled=True, preview_ttl_seconds=1800,
                    created_by_user_id=user_id,
                )
            )
            await session.commit()

    asyncio.run(seed())


def _seed_install(db_session_factory) -> None:
    from app.core.security.secrets import encrypt_secret

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(
                GitHubAppInstall(
                    app_id="123",
                    private_key_encrypted=encrypt_secret("pem"),
                    webhook_secret_encrypted=encrypt_secret(WEBHOOK_SECRET),
                )
            )
            await session.commit()

    asyncio.run(seed())


def _pr_payload(action: str, sha: str, ref: str) -> tuple[dict, bytes]:
    payload = {
        "action": action,
        "repository": {"full_name": "org/repo"},
        "pull_request": {
            "number": 21,
            "head": {
                "sha": sha,
                "ref": ref,
                "repo": {"fork": False, "clone_url": "https://github.com/org/repo.git"},
            },
        },
    }
    return payload, json.dumps(payload, separators=(",", ":")).encode()


def test_preview_config_is_capped_and_namespaced() -> None:
    project_id = uuid.UUID("11111111-2222-3333-4444-555555555555")
    config = preview_deploy_config(
        project_id=project_id, repo_full_name="org/repo", pr_number=7,
        head_sha="abc123", image="nginx:latest",
        env_vars={"PUBLIC_URL": "https://example.test"}, ttl_seconds=600,
    )
    assert config.name is not None
    assert config.name.startswith(f"pr-7-abc123-{project_id.hex[:8]}-")
    same = preview_deploy_config(
        project_id=project_id, repo_full_name="org/repo", pr_number=7,
        head_sha="abc123", image="nginx:latest",
        env_vars={"PUBLIC_URL": "https://example.test"}, ttl_seconds=600,
    )
    assert same.name is not None
    assert same.name != config.name
    other = preview_deploy_config(
        project_id=uuid.uuid4(), repo_full_name="org/repo", pr_number=7,
        head_sha="abc123", image="nginx:latest", env_vars={}, ttl_seconds=600,
    )
    assert other.name != config.name
    assert config.cpu_limit is not None and config.cpu_limit <= 0.5
    assert config.memory_limit is not None and config.memory_limit <= 512
    assert config.public_route is True
    assert "PREVIEW=true" in "=".join(f"{k}={v}" for k, v in config.labels.items())


def test_preview_rejects_secret_reference() -> None:
    with pytest.raises(PreviewSecretForbiddenError):
        preview_deploy_config(
            project_id=uuid.uuid4(), repo_full_name="org/repo", pr_number=8,
            head_sha="def", image="nginx", env_vars={"DB": "secret://DB_URL"},
            ttl_seconds=600,
        )


def test_collect_expired_previews_removes_expired_rows(db_session_factory) -> None:
    async def run() -> dict[str, object]:
        now = datetime.now(UTC)
        async with db_session_factory() as session:
            session.add(
                PreviewDeploy(
                    project_id=uuid.uuid4(), repo_full_name="org/repo", pr_number=11,
                    head_sha="aaa", container_id="container-expired",
                    container_name="pr-11-aaa", route_host="pr-11.example.test",
                    expires_at=now - timedelta(seconds=1),
                )
            )
            session.add(
                PreviewDeploy(
                    project_id=uuid.uuid4(), repo_full_name="org/repo", pr_number=12,
                    head_sha="bbb", container_id="container-live",
                    container_name="pr-12-bbb", route_host="pr-12.example.test",
                    expires_at=now + timedelta(hours=1),
                )
            )
            await session.commit()

        orchestrator = AsyncMock()
        router = AsyncMock()
        async with db_session_factory() as session:
            swept = await collect_expired_previews(session, orchestrator, router)
        async with db_session_factory() as session:
            rows = (await session.execute(
                select(PreviewDeploy).order_by(PreviewDeploy.pr_number)
            )).scalars().all()
        return {
            "swept": swept,
            "removed": [call.args[0] for call in orchestrator.remove.await_args_list],
            "routes": [call.args[0] for call in router.remove_route.await_args_list],
            "statuses": [row.status for row in rows],
        }

    result = asyncio.run(run())
    assert result["swept"] == 1
    assert result["removed"] == ["container-expired"]
    assert result["routes"] == ["pr-11-aaa"]
    assert result["statuses"] == ["expired", "pending"]


def test_webhook_creates_preview_and_teardown_closes_it(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    project_id = uuid.uuid4()
    _stub_preview_worker(monkeypatch)
    _seed_webhook(db_session_factory, project_id, seeded_user.id)
    url = "/webhooks/github"
    payload, body = _pr_payload("opened", "deadbeefcafe", "feature")
    assert api_client.post(
        url, content=body, headers=_headers(payload, "pull_request", "pr-open")
    ).json()["status"] == "received"

    async def get_row() -> PreviewDeploy:
        async with db_session_factory() as session:
            return (
                await session.execute(
                    select(PreviewDeploy).where(
                        PreviewDeploy.project_id == project_id,
                        PreviewDeploy.pr_number == 21,
                    )
                )
            ).scalar_one()

    row = asyncio.run(get_row())
    assert row.head_sha == "deadbeefcafe"
    assert row.repo_full_name == "org/repo"
    assert row.expires_at is not None

    closed, closed_body = _pr_payload("closed", "deadbeefcafe", "feature")
    assert api_client.post(
        url, content=closed_body, headers=_headers(closed, "pull_request", "pr-close")
    ).json()["status"] == "received"

    closed_row = asyncio.run(get_row())
    assert closed_row.status == "closed"
    assert closed_row.closed_at is not None


def test_webhook_deploys_pr_head_with_installation_token(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    project_id = uuid.uuid4()
    captured = _stub_preview_worker(monkeypatch)
    _seed_webhook(db_session_factory, project_id, seeded_user.id)

    payload, body = _pr_payload("opened", "deadbeefcafe", "feature/payments")
    assert api_client.post(
        "/webhooks/github",
        content=body,
        headers=_headers(payload, "pull_request", "pr-token-open"),
    ).json()["status"] == "received"

    args = captured["args"]
    assert isinstance(args, tuple)
    run_body = args[3]
    assert run_body.source_kind == "git"
    assert run_body.git_url == "https://github.com/org/repo.git"
    assert run_body.git_branch == "deadbeefcafe"  # pinned to the event's head SHA
    assert run_body.container_name is not None
    assert run_body.container_name.startswith(
        f"pr-21-deadbeef-{project_id.hex[:8]}-"
    )
    assert run_body.env_vars["PREVIEW"] == "true"
    assert run_body.cpu_limit == 0.5
    assert run_body.memory_limit == 512
    assert args[10] == "inst-token-xyz"  # installation token, no PAT fallback
    assert args[11] == "pr-"  # preview route prefix


def test_preview_worker_delegates_to_source_worker(
    db_session_factory, monkeypatch
) -> None:
    from app.api.routes import webhooks
    from app.api.schemas import RunFromSourceRequest

    forwarded: dict[str, object] = {}

    async def fake_source_worker(
        registry, job_id, session_factory, body, project_id, resolved_volumes,
        user_id, orchestrator, traffic_router, image_builder,
        access_token, route_label_prefix,
    ) -> None:
        forwarded["body"] = body
        forwarded["token"] = access_token
        forwarded["prefix"] = route_label_prefix

    monkeypatch.setattr(webhooks, "_run_container_deploy_worker", fake_source_worker)
    registry = AsyncMock()
    registry.get = AsyncMock(return_value=None)
    body = RunFromSourceRequest(
        source_kind="git", git_url="https://github.com/org/repo.git", git_branch="main"
    )
    asyncio.run(
        webhooks._run_preview_worker(
            registry, "job", db_session_factory, body, uuid.uuid4(), [],
            uuid.uuid4(), AsyncMock(), AsyncMock(), AsyncMock(),
            "inst-token-xyz", "pr-", uuid.uuid4(),
        )
    )
    assert forwarded["body"] is body
    assert forwarded["token"] == "inst-token-xyz"
    assert forwarded["prefix"] == "pr-"


def test_preview_worker_tears_down_row_closed_mid_build(
    db_session_factory, monkeypatch
) -> None:
    from types import SimpleNamespace

    from app.api.routes import webhooks
    from app.api.schemas import RunFromSourceRequest

    async def noop_source_worker(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(webhooks, "_run_container_deploy_worker", noop_source_worker)

    project_id = uuid.uuid4()
    preview_id = uuid.uuid4()
    closed_at = datetime.now(UTC) - timedelta(minutes=1)

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(
                PreviewDeploy(
                    id=preview_id, project_id=project_id, repo_full_name="org/repo",
                    pr_number=21, head_sha="abc", expires_at=datetime.now(UTC),
                    status="closed", closed_at=closed_at,
                )
            )
            await session.commit()

    asyncio.run(seed())

    removed: list[str] = []
    removed_routes: list[str] = []

    async def spy_remove(container_id: str, *, force: bool = False) -> None:
        removed.append(container_id)

    async def spy_remove_route(route_id: str) -> None:
        removed_routes.append(route_id)

    orchestrator = AsyncMock()
    orchestrator.remove = spy_remove
    router = AsyncMock()
    router.remove_route = spy_remove_route
    from app.core.deploy.jobs import DeployJobRegistry

    registry = cast(DeployJobRegistry, SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(
            status="succeeded",
            result={
                "container": {"id": "fresh-container", "name": "pr-21-abc-fresh"},
                "public_url": "https://pr.example.test/",
            },
        ))
    ))
    body = RunFromSourceRequest(
        source_kind="git", git_url="https://github.com/org/repo.git", git_branch="abc"
    )
    asyncio.run(
        webhooks._run_preview_worker(
            registry, "job", db_session_factory, body, project_id, [],
            uuid.uuid4(), orchestrator, router, AsyncMock(), "inst-token-xyz",
            "pr-", preview_id,
        )
    )

    assert removed == ["fresh-container"]
    assert removed_routes == ["pr-21-abc-fresh"]

    async def read_row() -> PreviewDeploy:
        async with db_session_factory() as session:
            row = await session.get(PreviewDeploy, preview_id)
            assert row is not None
            return row

    row = asyncio.run(read_row())
    assert row.status == "closed"
    assert row.closed_at == closed_at.replace(tzinfo=None)  # SQLite drops tzinfo
    assert row.public_url is None


def test_synchronize_previews_teardown_then_redeploy(
    api_client, db_session_factory, seeded_user, monkeypatch, fake_orchestrator
) -> None:
    project_id = uuid.uuid4()
    captured = _stub_preview_worker(monkeypatch)
    _seed_webhook(db_session_factory, project_id, seeded_user.id)

    async def seed_preview() -> None:
        async with db_session_factory() as session:
            session.add(
                PreviewDeploy(
                    project_id=project_id, repo_full_name="org/repo", pr_number=21,
                    head_sha="oldsha123", container_id="old-container-id",
                    container_name="pr-21-oldsha12", route_host="old.example.test",
                    public_url="https://old.example.test/",
                    expires_at=datetime.now(UTC) + timedelta(minutes=5),
                    status="deployed",
                )
            )
            await session.commit()

    asyncio.run(seed_preview())
    removed: list[str] = []

    async def spy_remove(container_id: str, *, force: bool = False) -> None:
        removed.append(container_id)

    monkeypatch.setattr(fake_orchestrator, "remove", spy_remove)
    payload, body = _pr_payload("synchronize", "newsha456", "feature/new")
    assert api_client.post(
        "/webhooks/github",
        content=body,
        headers=_headers(payload, "pull_request", "pr-sync"),
    ).json()["status"] == "received"

    assert removed == ["old-container-id"]
    args = captured["args"]
    assert isinstance(args, tuple)
    assert args[3].git_url == "https://github.com/org/repo.git"
    assert args[3].git_branch == "newsha456"  # pinned to the event's head SHA
    assert args[10] == "inst-token-xyz"

    async def get_row() -> PreviewDeploy:
        async with db_session_factory() as session:
            return (
                await session.execute(
                    select(PreviewDeploy).where(
                        PreviewDeploy.project_id == project_id,
                        PreviewDeploy.pr_number == 21,
                    )
                )
            ).scalar_one()

    row = asyncio.run(get_row())
    assert row.head_sha == "newsha456"
    assert row.status == "pending"
    assert row.closed_at is None
    assert row.container_id is None
    assert row.container_name is not None
    assert row.container_name.startswith(
        f"pr-21-newsha45-{project_id.hex[:8]}-"
    )
    assert row.route_host is None
    assert row.public_url is None


def test_previews_endpoint_returns_member_rows(
    api_client, db_session_factory, seeded_user: User
) -> None:
    from app.core.projects.repository import get_personal_project_id

    async def project_and_seed() -> uuid.UUID:
        async with db_session_factory() as session:
            user = await session.get(User, seeded_user.id)
            assert user is not None
            project_id = await get_personal_project_id(session, user)
            session.add(
                PreviewDeploy(
                    project_id=project_id, repo_full_name="org/repo", pr_number=31,
                    head_sha="cafe", public_url="https://pr-31.example.test/",
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                    status="deployed",
                )
            )
            await session.commit()
            return project_id

    project_id = asyncio.run(project_and_seed())
    entries = api_client.get(f"/api/projects/{project_id}/previews").json()
    assert len(entries) == 1
    assert entries[0]["pr_number"] == 31
    assert entries[0]["public_url"] == "https://pr-31.example.test/"


def test_preview_deploy_then_close_removes_route_by_container_name(
    api_client, db_session_factory, seeded_user, monkeypatch, noop_router,
    fake_orchestrator,
) -> None:
    from app.core.enums import BuildStrategy, SupportedLanguage
    from app.core.models import BuildResult, ProjectInfo

    monkeypatch.setenv("VELA_PUBLIC_ROUTE_DOMAIN", "example.test")

    async def fake_token(session, project_id, **kwargs) -> str:
        return "inst-token-xyz"

    monkeypatch.setattr("app.api.routes.webhooks.installation_token", fake_token)

    async def inline_spawn(registry, job_id, worker, *worker_args) -> None:
        await worker(*worker_args)

    monkeypatch.setattr("app.api.routes.webhooks.spawn_deploy_worker", inline_spawn)

    async def fake_build(self, source, *, tag, access_token=None, override=None, on_phase=None):
        assert access_token == "inst-token-xyz"
        assert source.git_url == "https://github.com/org/repo.git"
        return BuildResult(
            image_id="sha256:fake", image_tag=tag,
            strategy=BuildStrategy.GENERATED_DOCKERFILE, build_log="",
            project_info=ProjectInfo(language=SupportedLanguage.PYTHON),
        )

    monkeypatch.setattr(
        "app.core.build.default_image_builder.DefaultImageBuilder.build_from_source",
        fake_build,
    )

    removed_containers: list[str] = []
    removed_routes: list[str] = []
    original_container_remove = fake_orchestrator.remove
    original_route_remove = noop_router.remove_route

    async def spy_container_remove(container_id: str, *, force: bool = False) -> None:
        removed_containers.append(container_id)
        await original_container_remove(container_id, force=force)

    async def spy_route_remove(route_id: str) -> None:
        removed_routes.append(route_id)
        await original_route_remove(route_id)

    monkeypatch.setattr(fake_orchestrator, "remove", spy_container_remove)
    monkeypatch.setattr(noop_router, "remove_route", spy_route_remove)

    project_id = uuid.uuid4()
    _seed_webhook(db_session_factory, project_id, seeded_user.id)
    opened, opened_body = _pr_payload("opened", "deadbeefcafe", "feature")
    assert api_client.post(
        "/webhooks/github",
        content=opened_body,
        headers=_headers(opened, "pull_request", "pr-e2e-open"),
    ).json()["status"] == "received"

    async def get_preview() -> PreviewDeploy:
        async with db_session_factory() as session:
            return (
                await session.execute(
                    select(PreviewDeploy).where(
                        PreviewDeploy.project_id == project_id,
                        PreviewDeploy.pr_number == 21,
                    )
                )
            ).scalar_one()

    preview = asyncio.run(get_preview())
    assert preview.status == "deployed"
    assert preview.container_id is not None
    assert preview.container_name is not None
    assert preview.container_name.startswith(
        f"pr-21-deadbeef-{project_id.hex[:8]}-"
    )
    assert preview.route_host is None  # mirror never persisted it — the regression
    route_ids = [route.route_id for route in asyncio.run(noop_router.list_routes())]
    assert preview.container_name in route_ids

    closed, closed_body = _pr_payload("closed", "deadbeefcafe", "feature")
    assert api_client.post(
        "/webhooks/github",
        content=closed_body,
        headers=_headers(closed, "pull_request", "pr-e2e-close"),
    ).json()["status"] == "received"

    assert removed_containers == [preview.container_id]
    assert removed_routes == [preview.container_name]
    assert asyncio.run(get_preview()).status == "closed"


def test_unlinked_preview_config_is_ignored(
    api_client, db_session_factory, seeded_user
) -> None:
    """A staged config without a linked installation never routes a delivery."""
    project_id = uuid.uuid4()
    _seed_webhook(db_session_factory, project_id, seeded_user.id, linked=False)
    payload, body = _pr_payload("opened", "aaaabbbbcccc", "feature")
    delivery_id = "pr-no-app-link"
    response = api_client.post(
        "/webhooks/github",
        content=body,
        headers=_headers(payload, "pull_request", delivery_id),
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}

    async def row_counts() -> tuple[int, int]:
        async with db_session_factory() as session:
            deliveries = (
                await session.execute(
                    select(GitHubWebhookDelivery).where(
                        GitHubWebhookDelivery.delivery_id == delivery_id
                    )
                )
            ).scalars().all()
            previews = (
                await session.execute(
                    select(PreviewDeploy).where(
                        PreviewDeploy.project_id == project_id,
                        PreviewDeploy.pr_number == 21,
                    )
                )
            ).scalars().all()
            return len(deliveries), len(previews)

    assert asyncio.run(row_counts()) == (0, 0)


def test_closed_pr_after_relink_still_tears_down_preview(
    api_client, db_session_factory, seeded_user
) -> None:
    """A close delivery whose project no longer resolves must still close the
    PR's open preview instead of leaving it public until TTL GC."""
    project_id = uuid.uuid4()
    _seed_webhook(db_session_factory, project_id, seeded_user.id)

    async def seed_previews() -> datetime:
        terminal_closed_at = datetime.now(UTC) - timedelta(minutes=5)
        async with db_session_factory() as session:
            session.add(
                PreviewDeploy(
                    project_id=project_id, repo_full_name="org/repo", pr_number=21,
                    head_sha="oldsha123", container_id="open-container",
                    container_name="pr-21-open", route_host="open.example.test",
                    public_url="https://open.example.test/",
                    expires_at=datetime.now(UTC) + timedelta(minutes=5),
                    status="deployed",
                )
            )
            session.add(
                PreviewDeploy(
                    project_id=project_id, repo_full_name="org/repo", pr_number=22,
                    head_sha="oldsha456", container_id="terminal-container",
                    container_name="pr-22-term", expires_at=terminal_closed_at,
                    status="closed", closed_at=terminal_closed_at,
                )
            )
            # Relink: the project's webhook now points at a different repo, so
            # a close delivery for org/repo no longer resolves to it.
            config = await session.get(GitHubWebhookConfig, project_id)
            assert config is not None
            config.repo_full_name = "org/other"
            await session.commit()
            return terminal_closed_at

    terminal_closed_at = asyncio.run(seed_previews())
    payload, body = _pr_payload("closed", "oldsha123", "feature")
    response = api_client.post(
        "/webhooks/github",
        content=body,
        headers=_headers(payload, "pull_request", "pr-relink-close"),
    )
    assert response.json() == {"status": "received"}

    async def rows() -> dict[int, PreviewDeploy]:
        async with db_session_factory() as session:
            result = (
                await session.execute(
                    select(PreviewDeploy).where(
                        PreviewDeploy.project_id == project_id
                    )
                )
            ).scalars().all()
            return {row.pr_number: row for row in result}

    closed_rows = asyncio.run(rows())
    assert closed_rows[21].status == "closed"
    assert closed_rows[21].closed_at is not None
    # The already-terminal row is left untouched.
    assert closed_rows[22].closed_at == terminal_closed_at.replace(tzinfo=None)


def test_collect_expired_previews_survives_remove_errors(db_session_factory) -> None:
    async def run() -> dict[str, object]:
        now = datetime.now(UTC)
        async with db_session_factory() as session:
            for pr_number, container, route in (
                (41, "missing-container", "pr-41-missing"),
                (42, "ok-container", "pr-42-ok"),
            ):
                session.add(
                    PreviewDeploy(
                        project_id=uuid.uuid4(), repo_full_name="org/repo",
                        pr_number=pr_number, head_sha="abc",
                        container_id=container, container_name=route,
                        expires_at=now - timedelta(seconds=1),
                    )
                )
            await session.commit()

        orchestrator = AsyncMock()
        orchestrator.remove.side_effect = [
            ContainerNotFoundError("missing-container"), None,
        ]
        router = AsyncMock()
        router.remove_route.side_effect = [
            RouteNotFoundError("pr-41-missing"), None,
        ]
        async with db_session_factory() as session:
            swept = await collect_expired_previews(session, orchestrator, router)
        async with db_session_factory() as session:
            rows = (await session.execute(
                select(PreviewDeploy).order_by(PreviewDeploy.pr_number)
            )).scalars().all()
        return {
            "swept": swept,
            "statuses": [row.status for row in rows],
            "closed": [row.closed_at is not None for row in rows],
        }

    result = asyncio.run(run())
    assert result["swept"] == 2
    assert result["statuses"] == ["expired", "expired"]
    assert result["closed"] == [True, True]


def test_collect_expired_previews_retries_failed_removals(db_session_factory) -> None:
    async def run() -> dict[str, object]:
        now = datetime.now(UTC)
        async with db_session_factory() as session:
            for pr_number, container in ((51, "stuck-container"), (52, "ok-container")):
                session.add(
                    PreviewDeploy(
                        project_id=uuid.uuid4(), repo_full_name="org/repo",
                        pr_number=pr_number, head_sha="abc",
                        container_id=container, container_name=f"pr-{pr_number}-abc",
                        expires_at=now - timedelta(seconds=1),
                    )
                )
            await session.commit()

        state = {"fail": True}

        async def maybe_fail_remove(container_id: str, *, force: bool = False) -> None:
            if container_id == "stuck-container" and state["fail"]:
                raise RuntimeError("provider down")

        orchestrator = AsyncMock()
        orchestrator.remove.side_effect = maybe_fail_remove
        router = AsyncMock()
        async with db_session_factory() as session:
            first_swept = await collect_expired_previews(session, orchestrator, router)

        async def read_rows() -> dict[int, PreviewDeploy]:
            async with db_session_factory() as session:
                rows = (await session.execute(
                    select(PreviewDeploy).where(PreviewDeploy.pr_number.in_([51, 52]))
                )).scalars().all()
                return {row.pr_number: row for row in rows}

        after_first = await read_rows()
        snapshot = {
            "first_swept": first_swept,
            "stuck_closed": after_first[51].closed_at is not None,
            "stuck_status": after_first[51].status,
            "ok_closed": after_first[52].closed_at is not None,
            "ok_status": after_first[52].status,
        }

        state["fail"] = False
        async with db_session_factory() as session:
            second_swept = await collect_expired_previews(session, orchestrator, router)
        after_second = await read_rows()
        snapshot["second_swept"] = second_swept
        snapshot["stuck_closed_after_retry"] = after_second[51].closed_at is not None
        snapshot["stuck_status_after_retry"] = after_second[51].status
        return snapshot

    result = asyncio.run(run())
    assert result["first_swept"] == 2
    assert result["stuck_closed"] is False
    assert result["stuck_status"] == "close_pending"
    assert result["ok_closed"] is True
    assert result["ok_status"] == "expired"
    assert result["second_swept"] == 1
    assert result["stuck_closed_after_retry"] is True
    assert result["stuck_status_after_retry"] == "closed"


def test_token_network_failure_allows_same_delivery_retry(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    project_id = uuid.uuid4()
    state = {"fail": True}
    captured: list[object] = []

    async def flaky_token(session, project_id, **kwargs) -> str:
        if state["fail"]:
            raise httpx.ConnectError("connection refused")
        return "inst-token-xyz"

    async def capture_spawn(registry, job_id, worker, *worker_args) -> None:
        captured.append(worker_args)

    monkeypatch.setattr("app.api.routes.webhooks.installation_token", flaky_token)
    monkeypatch.setattr("app.api.routes.webhooks.spawn_deploy_worker", capture_spawn)
    _seed_webhook(db_session_factory, project_id, seeded_user.id)
    payload, body = _pr_payload("opened", "aaaabbbbcccc", "feature")
    headers = _headers(payload, "pull_request", "pr-retry-same-id")
    url = "/webhooks/github"

    first = api_client.post(url, content=body, headers=headers)
    assert first.status_code == 503
    assert first.json()["status"] == "failed"

    async def delivery_count() -> int:
        async with db_session_factory() as session:
            return len((await session.execute(
                select(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id == "pr-retry-same-id"
                )
            )).scalars().all())

    assert asyncio.run(delivery_count()) == 0

    state["fail"] = False
    assert api_client.post(url, content=body, headers=headers).json() == {
        "status": "received"
    }
    assert len(captured) == 1


def test_preview_quota_gate_fails_row_without_spawning(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    project_id = uuid.uuid4()
    captured: list[object] = []

    async def fake_token(session, project_id, **kwargs) -> str:
        return "inst-token-xyz"

    async def capture_spawn(registry, job_id, worker, *worker_args) -> None:
        captured.append(worker_args)

    async def over_quota(*args, **kwargs) -> None:
        raise TeamComputeQuotaExceededError(
            "Team compute quota exceeded for running containers"
        )

    monkeypatch.setattr("app.api.routes.webhooks.installation_token", fake_token)
    monkeypatch.setattr("app.api.routes.webhooks.spawn_deploy_worker", capture_spawn)
    monkeypatch.setattr(
        "app.api.routes.webhooks.enforce_team_compute_capacity", over_quota
    )
    _seed_webhook(db_session_factory, project_id, seeded_user.id)
    payload, body = _pr_payload("opened", "ddddeeeeffff", "feature")
    delivery_id = "pr-over-quota"
    assert api_client.post(
        "/webhooks/github",
        content=body,
        headers=_headers(payload, "pull_request", delivery_id),
    ).json() == {"status": "failed"}
    assert captured == []

    async def get_rows() -> tuple[GitHubWebhookDelivery, PreviewDeploy]:
        async with db_session_factory() as session:
            delivery = (
                await session.execute(
                    select(GitHubWebhookDelivery).where(
                        GitHubWebhookDelivery.delivery_id == delivery_id
                    )
                )
            ).scalar_one()
            preview = (
                await session.execute(
                    select(PreviewDeploy).where(
                        PreviewDeploy.project_id == project_id,
                        PreviewDeploy.pr_number == 21,
                    )
                )
            ).scalar_one()
            return delivery, preview

    delivery, preview = asyncio.run(get_rows())
    assert delivery.status == "failed"
    assert "quota" in (delivery.error or "").lower()
    assert preview.status == "failed"


def test_preview_storage_quota_gate_fails_row_without_spawning(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    project_id = uuid.uuid4()
    captured: list[object] = []

    async def fake_token(session, project_id, **kwargs) -> str:
        return "inst-token-xyz"

    async def capture_spawn(registry, job_id, worker, *worker_args) -> None:
        captured.append(worker_args)

    async def over_storage(*args, **kwargs) -> None:
        raise TeamStorageQuotaExceededError("Team storage quota exceeded")

    monkeypatch.setattr("app.api.routes.webhooks.installation_token", fake_token)
    monkeypatch.setattr("app.api.routes.webhooks.spawn_deploy_worker", capture_spawn)
    monkeypatch.setattr(
        "app.api.routes.webhooks.enforce_team_storage_capacity", over_storage
    )
    _seed_webhook(db_session_factory, project_id, seeded_user.id)
    payload, body = _pr_payload("opened", "eeeeffff0000", "feature")
    delivery_id = "pr-storage-quota"
    assert api_client.post(
        "/webhooks/github",
        content=body,
        headers=_headers(payload, "pull_request", delivery_id),
    ).json() == {"status": "failed"}
    assert captured == []

    async def get_rows() -> tuple[GitHubWebhookDelivery, PreviewDeploy]:
        async with db_session_factory() as session:
            delivery = (
                await session.execute(
                    select(GitHubWebhookDelivery).where(
                        GitHubWebhookDelivery.delivery_id == delivery_id
                    )
                )
            ).scalar_one()
            preview = (
                await session.execute(
                    select(PreviewDeploy).where(
                        PreviewDeploy.project_id == project_id,
                        PreviewDeploy.pr_number == 21,
                    )
                )
            ).scalar_one()
            return delivery, preview

    delivery, preview = asyncio.run(get_rows())
    assert delivery.status == "failed"
    assert "storage quota" in (delivery.error or "").lower()
    assert preview.status == "failed"


def test_close_commits_receipt_before_side_effect_and_gc_retries(
    api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, noop_router,
) -> None:
    project_id = uuid.uuid4()
    _seed_webhook(db_session_factory, project_id, seeded_user.id)

    async def seed_preview() -> None:
        async with db_session_factory() as session:
            session.add(PreviewDeploy(
                project_id=project_id, repo_full_name="org/repo", pr_number=21,
                head_sha="abc", container_id="container-21",
                container_name="pr-21-abc", expires_at=datetime.now(UTC),
                status="deployed",
            ))
            await session.commit()

    asyncio.run(seed_preview())
    state = {"fail": True}
    seen: list[tuple[str, str, object]] = []

    async def maybe_fail(container_id: str, *, force: bool = False) -> None:
        async with db_session_factory() as observer:
            receipt = (await observer.execute(
                select(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id == "close-before-side-effect"
                )
            )).scalar_one_or_none()
            preview = (await observer.execute(
                select(PreviewDeploy).where(PreviewDeploy.pr_number == 21)
            )).scalar_one()
            assert receipt is not None
            seen.append((receipt.status, preview.status, preview.closed_at))
        if state["fail"]:
            raise RuntimeError("provider down")

    monkeypatch.setattr(fake_orchestrator, "remove", maybe_fail)
    payload, body = _pr_payload("closed", "abc", "feature")
    response = api_client.post(
        "/webhooks/github", content=body,
        headers=_headers(payload, "pull_request", "close-before-side-effect"),
    )
    assert response.json() == {"status": "failed"}
    assert seen == [("close_pending", "close_pending", None)]

    async def read_state():
        async with db_session_factory() as session:
            preview = (await session.execute(
                select(PreviewDeploy).where(PreviewDeploy.pr_number == 21)
            )).scalar_one()
            receipt = (await session.execute(
                select(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id == "close-before-side-effect"
                )
            )).scalar_one()
            return preview.status, preview.closed_at, receipt.status

    assert asyncio.run(read_state()) == ("close_pending", None, "close_pending")
    state["fail"] = False

    async def sweep_once() -> None:
        async with db_session_factory() as session:
            await collect_expired_previews(session, fake_orchestrator, noop_router)

    asyncio.run(sweep_once())
    final_preview_status, final_closed_at, final_receipt_status = asyncio.run(read_state())
    assert final_preview_status == "closed"
    assert final_closed_at is not None
    assert final_receipt_status == "closed"


def test_duplicate_close_receipt_does_nothing(
    api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, noop_router,
) -> None:
    project_id = uuid.uuid4()
    _seed_webhook(db_session_factory, project_id, seeded_user.id)

    async def seed_preview() -> None:
        async with db_session_factory() as session:
            session.add(PreviewDeploy(
                project_id=project_id, repo_full_name="org/repo", pr_number=21,
                head_sha="abc", container_id="dupe-container",
                container_name="pr-21-dupe",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                status="deployed",
            ))
            await session.commit()

    asyncio.run(seed_preview())
    removed: list[str] = []

    async def spy_remove(container_id: str, *, force: bool = False) -> None:
        removed.append(container_id)

    monkeypatch.setattr(fake_orchestrator, "remove", spy_remove)
    payload, body = _pr_payload("closed", "abc", "feature")
    headers = _headers(payload, "pull_request", "dupe-close")
    first = api_client.post("/webhooks/github", content=body, headers=headers)
    second = api_client.post("/webhooks/github", content=body, headers=headers)
    assert first.json() == {"status": "received"}
    assert second.json() == {"status": "duplicate"}
    assert removed == ["dupe-container"]

    async def read_state():
        async with db_session_factory() as session:
            receipts = (await session.execute(
                select(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id == "dupe-close"
                )
            )).scalars().all()
            preview = (await session.execute(
                select(PreviewDeploy).where(PreviewDeploy.pr_number == 21)
            )).scalar_one()
            return len(receipts), receipts[0].status, preview.status

    assert asyncio.run(read_state()) == (1, "closed", "closed")


def test_close_closes_open_previews_across_projects_with_normalized_repo(
    api_client, db_session_factory, seeded_user,
) -> None:
    project_a, project_b = uuid.uuid4(), uuid.uuid4()
    _seed_webhook(db_session_factory, project_a, seeded_user.id)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    preview_a = uuid.UUID("00000000-0000-0000-0000-000000000002")
    preview_b = uuid.UUID("00000000-0000-0000-0000-000000000001")

    async def seed() -> None:
        async with db_session_factory() as session:
            config = await session.get(GitHubWebhookConfig, project_a)
            assert config is not None
            config.repo_full_name = "org/other"
            session.add(PreviewDeploy(
                id=preview_a, project_id=project_a, repo_full_name="org/repo",
                pr_number=21, head_sha="a", container_id="container-a",
                container_name="pr-21-a",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                status="deployed", created_at=base,
            ))
            session.add(PreviewDeploy(
                id=preview_b, project_id=project_b, repo_full_name="Org/Repo",
                pr_number=21, head_sha="b", container_id="container-b",
                container_name="pr-21-b",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                status="deployed", created_at=base,
            ))
            await session.commit()

    asyncio.run(seed())
    payload, _ = _pr_payload("closed", "b", "feature")
    payload["repository"]["full_name"] = "ORG/REPO"
    body = json.dumps(payload, separators=(",", ":")).encode()
    response = api_client.post(
        "/webhooks/github", content=body,
        headers=_headers(payload, "pull_request", "cross-project-close"),
    )
    assert response.json() == {"status": "received"}

    async def read_state():
        async with db_session_factory() as session:
            starts = []
            for preview_id in (preview_a, preview_b):
                row = await session.get(PreviewDeploy, preview_id)
                assert row is not None
                starts.append((row.status, row.closed_at is not None))
            receipt = (await session.execute(
                select(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id == "cross-project-close"
                )
            )).scalar_one()
            return starts, receipt.project_id, receipt.status

    starts, receipt_project, receipt_status = asyncio.run(read_state())
    assert starts == [("closed", True), ("closed", True)]
    assert receipt_project == project_b
    assert receipt_status == "closed"


def test_unresolved_close_without_preview_keeps_null_receipt(
    api_client, db_session_factory,
) -> None:
    _seed_install(db_session_factory)
    payload, body = _pr_payload("closed", "abc", "feature")
    response = api_client.post(
        "/webhooks/github", content=body,
        headers=_headers(payload, "pull_request", "unresolved-null-close"),
    )
    assert response.json() == {"status": "ignored"}

    async def receipt_state():
        async with db_session_factory() as session:
            receipt = (await session.execute(
                select(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id == "unresolved-null-close"
                )
            )).scalar_one()
            return receipt.project_id, receipt.status, receipt.event, receipt.action

    assert asyncio.run(receipt_state()) == (None, "closed", "pull_request", "closed")


def test_unresolved_close_with_preview_returns_received(
    api_client, db_session_factory, seeded_user,
) -> None:
    project_id = uuid.uuid4()
    _seed_webhook(db_session_factory, project_id, seeded_user.id)

    async def seed() -> None:
        async with db_session_factory() as session:
            config = await session.get(GitHubWebhookConfig, project_id)
            assert config is not None
            config.repo_full_name = "org/other"
            session.add(PreviewDeploy(
                project_id=project_id, repo_full_name="org/repo", pr_number=21,
                head_sha="abc", container_id="orphan-container",
                container_name="pr-21-orphan",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                status="deployed",
            ))
            await session.commit()

    asyncio.run(seed())
    payload, body = _pr_payload("closed", "abc", "feature")
    response = api_client.post(
        "/webhooks/github", content=body,
        headers=_headers(payload, "pull_request", "unresolved-preview-close"),
    )
    assert response.json() == {"status": "received"}

    async def read_state():
        async with db_session_factory() as session:
            preview = (await session.execute(
                select(PreviewDeploy).where(PreviewDeploy.pr_number == 21)
            )).scalar_one()
            receipt = (await session.execute(
                select(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id == "unresolved-preview-close"
                )
            )).scalar_one()
            return preview.status, preview.closed_at is not None, receipt.project_id, receipt.status

    assert asyncio.run(read_state()) == ("closed", True, project_id, "closed")


def test_not_found_removal_is_success(
    api_client, db_session_factory, seeded_user, fake_orchestrator, noop_router,
) -> None:
    project_id = uuid.uuid4()
    _seed_webhook(db_session_factory, project_id, seeded_user.id)

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(PreviewDeploy(
                project_id=project_id, repo_full_name="org/repo", pr_number=21,
                head_sha="abc", container_id="gone-container",
                container_name="pr-21-gone", route_host="gone.example.test",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                status="deployed",
            ))
            await session.commit()

    asyncio.run(seed())
    payload, body = _pr_payload("closed", "abc", "feature")
    response = api_client.post(
        "/webhooks/github", content=body,
        headers=_headers(payload, "pull_request", "not-found-close"),
    )
    assert response.json() == {"status": "received"}

    async def read_state():
        async with db_session_factory() as session:
            preview = (await session.execute(
                select(PreviewDeploy).where(PreviewDeploy.pr_number == 21)
            )).scalar_one()
            receipt = (await session.execute(
                select(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id == "not-found-close"
                )
            )).scalar_one()
            return preview.status, preview.closed_at is not None, receipt.status

    assert asyncio.run(read_state()) == ("closed", True, "closed")


def test_gc_retries_unexpired_close_pending_preview_and_receipt(
    db_session_factory, fake_orchestrator, noop_router,
) -> None:
    project_id = uuid.uuid4()

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(PreviewDeploy(
                project_id=project_id, repo_full_name="org/repo", pr_number=21,
                head_sha="abc", container_id="pending-container",
                container_name="pr-21-pending",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                status="close_pending",
            ))
            session.add(GitHubWebhookDelivery(
                delivery_id="gc-close-pending", project_id=project_id,
                repo_full_name="Org/Repo", event="pull_request", action="closed",
                pr_number=21, status="close_pending", error="provider down",
            ))
            await session.commit()

    asyncio.run(seed())

    async def sweep() -> int:
        async with db_session_factory() as session:
            return await collect_expired_previews(
                session, fake_orchestrator, noop_router
            )

    assert asyncio.run(sweep()) == 1

    async def read_state():
        async with db_session_factory() as session:
            preview = (await session.execute(
                select(PreviewDeploy).where(PreviewDeploy.pr_number == 21)
            )).scalar_one()
            receipt = (await session.execute(
                select(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id == "gc-close-pending"
                )
            )).scalar_one()
            return (
                preview.status,
                preview.closed_at is not None,
                receipt.status,
                receipt.error,
            )

    assert asyncio.run(read_state()) == ("closed", True, "closed", None)


def test_failed_close_then_reopen_gc_keeps_reopened_preview(
    api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, noop_router,
) -> None:
    project_id = uuid.uuid4()
    _seed_webhook(db_session_factory, project_id, seeded_user.id)
    _stub_preview_worker(monkeypatch)

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(PreviewDeploy(
                project_id=project_id, repo_full_name="org/repo", pr_number=21,
                head_sha="oldsha", container_id="old-container",
                container_name="pr-21-old", route_host="old.example.test",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                status="deployed",
            ))
            await session.commit()

    asyncio.run(seed())
    state = {"fail": True}
    calls: list[str] = []

    async def maybe_remove(container_id: str, *, force: bool = False) -> None:
        calls.append(container_id)
        if state["fail"]:
            raise RuntimeError("provider down")

    monkeypatch.setattr(fake_orchestrator, "remove", maybe_remove)
    closed, closed_body = _pr_payload("closed", "oldsha", "feature")
    failed = api_client.post(
        "/webhooks/github", content=closed_body,
        headers=_headers(closed, "pull_request", "close-fails-before-reopen"),
    )
    assert failed.json() == {"status": "failed"}
    state["fail"] = False
    opened, opened_body = _pr_payload("opened", "newsha789", "feature")
    reopened = api_client.post(
        "/webhooks/github", content=opened_body,
        headers=_headers(opened, "pull_request", "reopen-after-closed"),
    )
    assert reopened.json() == {"status": "received"}
    assert len(calls) == 2

    async def sweep() -> int:
        async with db_session_factory() as session:
            return await collect_expired_previews(
                session, fake_orchestrator, noop_router
            )

    assert asyncio.run(sweep()) == 0
    assert len(calls) == 2

    async def read_state():
        async with db_session_factory() as session:
            preview = (await session.execute(
                select(PreviewDeploy).where(PreviewDeploy.pr_number == 21)
            )).scalar_one()
            receipt = (await session.execute(
                select(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id == "close-fails-before-reopen"
                )
            )).scalar_one()
            return (
                preview.status,
                preview.closed_at,
                preview.head_sha,
                receipt.status,
                receipt.error,
            )

    assert asyncio.run(read_state()) == ("pending", None, "newsha789", "closed", None)


def test_preview_worker_failed_teardown_stays_close_pending(
    db_session_factory, monkeypatch,
) -> None:
    from types import SimpleNamespace

    from app.api.routes import webhooks
    from app.api.schemas import RunFromSourceRequest

    async def noop_source_worker(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(webhooks, "_run_container_deploy_worker", noop_source_worker)
    project_id = uuid.uuid4()
    preview_id = uuid.uuid4()

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(PreviewDeploy(
                id=preview_id, project_id=project_id, repo_full_name="org/repo",
                pr_number=21, head_sha="abc", expires_at=datetime.now(UTC),
                status="close_pending",
            ))
            await session.commit()

    asyncio.run(seed())

    async def failing_remove(container_id: str, *, force: bool = False) -> None:
        raise RuntimeError("provider down")

    orchestrator = AsyncMock()
    orchestrator.remove = failing_remove
    router = AsyncMock()
    from app.core.deploy.jobs import DeployJobRegistry

    registry = cast(DeployJobRegistry, SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(
            status="succeeded",
            result={
                "container": {"id": "fresh-container", "name": "pr-21-abc-fresh"},
                "public_url": "https://pr.example.test/",
            },
        ))
    ))
    body = RunFromSourceRequest(
        source_kind="git", git_url="https://github.com/org/repo.git", git_branch="abc"
    )
    asyncio.run(
        webhooks._run_preview_worker(
            registry, "job", db_session_factory, body, project_id, [],
            uuid.uuid4(), orchestrator, router, AsyncMock(), "inst-token-xyz",
            "pr-", preview_id,
        )
    )

    async def read_row() -> PreviewDeploy:
        async with db_session_factory() as session:
            row = await session.get(PreviewDeploy, preview_id)
            assert row is not None
            return row

    row = asyncio.run(read_row())
    assert row.status == "close_pending"
    assert row.closed_at is None
    assert row.container_id == "fresh-container"
    assert row.container_name == "pr-21-abc-fresh"


def test_gc_does_not_overwrite_concurrent_reopen(db_session_factory) -> None:
    project_id = uuid.uuid4()
    preview_id = uuid.uuid4()

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(PreviewDeploy(
                id=preview_id, project_id=project_id, repo_full_name="org/repo",
                pr_number=61, head_sha="oldsha", container_id="old-container",
                container_name="pr-61-old",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                status="close_pending",
            ))
            await session.commit()

    asyncio.run(seed())
    reopened = {"done": False}

    async def remove_and_reopen(container_id: str, *, force: bool = False) -> None:
        assert container_id == "old-container"
        async with db_session_factory() as other:
            row = (await other.execute(
                select(PreviewDeploy).where(PreviewDeploy.id == preview_id)
            )).scalar_one()
            row.status = "pending"
            row.head_sha = "newsha"
            row.closed_at = None
            row.container_id = "new-container"
            row.container_name = "pr-61-new"
            row.expires_at = datetime.now(UTC) + timedelta(hours=1)
            await other.commit()
        reopened["done"] = True

    orchestrator = AsyncMock()
    orchestrator.remove = remove_and_reopen
    router = AsyncMock()

    async def sweep() -> int:
        async with db_session_factory() as session:
            return await collect_expired_previews(session, orchestrator, router)

    swept = asyncio.run(sweep())
    assert reopened["done"] is True
    assert swept == 0

    async def read_row():
        async with db_session_factory() as session:
            row = await session.get(PreviewDeploy, preview_id)
            assert row is not None
            return row.status, row.closed_at, row.head_sha, row.container_id

    assert asyncio.run(read_row()) == (
        "pending", None, "newsha", "new-container"
    )


def test_preview_worker_locks_and_refreshes_row_before_commit(
    db_session_factory, monkeypatch,
) -> None:
    from types import SimpleNamespace

    from app.api.routes import webhooks
    from app.api.schemas import RunFromSourceRequest
    from app.core.deploy.jobs import DeployJobRegistry

    async def noop_source_worker(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(webhooks, "_run_container_deploy_worker", noop_source_worker)
    project_id = uuid.uuid4()
    preview_id = uuid.uuid4()

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(PreviewDeploy(
                id=preview_id, project_id=project_id, repo_full_name="org/repo",
                pr_number=62, head_sha="abc", expires_at=datetime.now(UTC),
                status="pending",
            ))
            await session.commit()

    asyncio.run(seed())

    class StaleSessionFactory:
        def __init__(self) -> None:
            self._cm = None
            self._session = None
            self._stale = None

        def __call__(self):
            return self

        async def __aenter__(self):
            self._cm = db_session_factory()
            self._session = await self._cm.__aenter__()
            self._stale = await self._session.get(PreviewDeploy, preview_id)
            async with db_session_factory() as closer:
                row = (await closer.execute(
                    select(PreviewDeploy).where(PreviewDeploy.id == preview_id)
                )).scalar_one()
                row.status = "closed"
                row.closed_at = datetime.now(UTC)
                await closer.commit()
            return self._session

        async def __aexit__(self, *args):
            assert self._cm is not None
            return await self._cm.__aexit__(*args)

    removed: list[str] = []
    removed_routes: list[str] = []

    async def spy_remove(container_id: str, *, force: bool = False) -> None:
        removed.append(container_id)

    async def spy_remove_route(route_id: str) -> None:
        removed_routes.append(route_id)

    orchestrator = AsyncMock()
    orchestrator.remove = spy_remove
    router = AsyncMock()
    router.remove_route = spy_remove_route
    registry = cast(DeployJobRegistry, SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(
            status="succeeded",
            result={
                "container": {"id": "fresh-container", "name": "pr-62-abc-fresh"},
                "public_url": "https://pr.example.test/",
            },
        ))
    ))
    body = RunFromSourceRequest(
        source_kind="git", git_url="https://github.com/org/repo.git", git_branch="abc"
    )
    asyncio.run(
        webhooks._run_preview_worker(
            registry, "job", cast(Any, StaleSessionFactory()), body,
            project_id, [], uuid.uuid4(), orchestrator, router, AsyncMock(),
            "inst-token-xyz", "pr-", preview_id,
        )
    )

    async def read_row():
        async with db_session_factory() as session:
            row = await session.get(PreviewDeploy, preview_id)
            assert row is not None
            return row.status, row.closed_at, row.container_id, row.public_url

    status, closed_at, container_id, public_url = asyncio.run(read_row())
    assert status == "closed"
    assert closed_at is not None
    assert removed == ["fresh-container"]
    assert removed_routes == ["pr-62-abc-fresh"]
    assert container_id == "fresh-container"
    assert public_url is None


def test_preview_worker_leaves_newer_build_on_same_row_untouched(
    db_session_factory, monkeypatch,
) -> None:
    from types import SimpleNamespace

    from app.api.routes import webhooks
    from app.api.schemas import RunFromSourceRequest
    from app.core.deploy.jobs import DeployJobRegistry

    async def noop_source_worker(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(webhooks, "_run_container_deploy_worker", noop_source_worker)
    project_id = uuid.uuid4()
    preview_id = uuid.uuid4()

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(PreviewDeploy(
                id=preview_id, project_id=project_id, repo_full_name="org/repo",
                pr_number=63, head_sha="newsha", expires_at=datetime.now(UTC),
                status="pending",
            ))
            await session.commit()

    asyncio.run(seed())
    removed: list[str] = []
    removed_routes: list[str] = []

    async def spy_remove(container_id: str, *, force: bool = False) -> None:
        removed.append(container_id)

    async def spy_remove_route(route_id: str) -> None:
        removed_routes.append(route_id)

    orchestrator = AsyncMock()
    orchestrator.remove = spy_remove
    router = AsyncMock()
    router.remove_route = spy_remove_route
    registry = cast(DeployJobRegistry, SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(
            status="succeeded",
            result={
                "container": {"id": "old-container", "name": "pr-63-oldsha-fresh"},
                "public_url": "https://old.example.test/",
            },
        ))
    ))
    body = RunFromSourceRequest(
        source_kind="git", git_url="https://github.com/org/repo.git", git_branch="oldsha"
    )
    asyncio.run(
        webhooks._run_preview_worker(
            registry, "job", db_session_factory, body, project_id, [],
            uuid.uuid4(), orchestrator, router, AsyncMock(), "inst-token-xyz",
            "pr-", preview_id,
        )
    )

    async def read_row():
        async with db_session_factory() as session:
            row = await session.get(PreviewDeploy, preview_id)
            assert row is not None
            return (
                row.status, row.head_sha, row.container_id,
                row.container_name, row.public_url, row.closed_at,
            )

    assert removed == ["old-container"]
    assert removed_routes == ["pr-63-oldsha-fresh"]
    assert asyncio.run(read_row()) == (
        "pending", "newsha", None, None, None, None
    )


def test_preview_worker_same_sha_reopen_old_success_does_not_overwrite(
    db_session_factory, monkeypatch,
) -> None:
    from types import SimpleNamespace

    from app.api.routes import webhooks
    from app.api.schemas import RunFromSourceRequest
    from app.core.deploy.jobs import DeployJobRegistry

    async def noop_source_worker(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(webhooks, "_run_container_deploy_worker", noop_source_worker)
    project_id = uuid.uuid4()
    preview_id = uuid.uuid4()
    old_name = f"pr-64-abc-{project_id.hex[:8]}-oldbuild"
    new_name = f"pr-64-abc-{project_id.hex[:8]}-newbuild"

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(PreviewDeploy(
                id=preview_id, project_id=project_id, repo_full_name="org/repo",
                pr_number=64, head_sha="abc", container_name=new_name,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                status="pending",
            ))
            await session.commit()

    asyncio.run(seed())
    removed: list[str] = []
    removed_routes: list[str] = []

    async def spy_remove(container_id: str, *, force: bool = False) -> None:
        removed.append(container_id)

    async def spy_remove_route(route_id: str) -> None:
        removed_routes.append(route_id)

    orchestrator = AsyncMock()
    orchestrator.remove = spy_remove
    router = AsyncMock()
    router.remove_route = spy_remove_route
    registry = cast(DeployJobRegistry, SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(
            status="succeeded",
            result={
                "container": {"id": "old-container", "name": "old-route"},
                "public_url": "https://old.example.test/",
            },
        ))
    ))
    body = RunFromSourceRequest(
        source_kind="git", git_url="https://github.com/org/repo.git",
        git_branch="abc", container_name=old_name,
    )
    asyncio.run(
        webhooks._run_preview_worker(
            registry, "job", db_session_factory, body, project_id, [],
            uuid.uuid4(), orchestrator, router, AsyncMock(), "inst-token-xyz",
            "pr-", preview_id,
        )
    )

    assert removed == ["old-container"]
    assert removed_routes == ["old-route"]

    async def read_row():
        async with db_session_factory() as session:
            row = await session.get(PreviewDeploy, preview_id)
            assert row is not None
            return (
                row.status, row.head_sha, row.container_name,
                row.container_id, row.public_url, row.closed_at,
            )

    assert asyncio.run(read_row()) == (
        "pending", "abc", new_name, None, None, None
    )


def test_preview_worker_same_sha_reopen_old_failure_does_not_fail_new_build(
    db_session_factory, monkeypatch,
) -> None:
    from types import SimpleNamespace

    from app.api.routes import webhooks
    from app.api.schemas import RunFromSourceRequest
    from app.core.deploy.jobs import DeployJobRegistry

    async def noop_source_worker(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(webhooks, "_run_container_deploy_worker", noop_source_worker)
    project_id = uuid.uuid4()
    preview_id = uuid.uuid4()
    old_name = f"pr-65-abc-{project_id.hex[:8]}-oldbuild"
    new_name = f"pr-65-abc-{project_id.hex[:8]}-newbuild"

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(PreviewDeploy(
                id=preview_id, project_id=project_id, repo_full_name="org/repo",
                pr_number=65, head_sha="abc", container_name=new_name,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                status="pending",
            ))
            await session.commit()

    asyncio.run(seed())
    registry = cast(DeployJobRegistry, SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(
            status="failed", result=None, error="old build failed",
        ))
    ))
    body = RunFromSourceRequest(
        source_kind="git", git_url="https://github.com/org/repo.git",
        git_branch="abc", container_name=old_name,
    )
    asyncio.run(
        webhooks._run_preview_worker(
            registry, "job", db_session_factory, body, project_id, [],
            uuid.uuid4(), AsyncMock(), AsyncMock(), AsyncMock(),
            "inst-token-xyz", "pr-", preview_id,
        )
    )

    async def read_row():
        async with db_session_factory() as session:
            row = await session.get(PreviewDeploy, preview_id)
            assert row is not None
            return row.status, row.head_sha, row.container_name, row.closed_at

    assert asyncio.run(read_row()) == ("pending", "abc", new_name, None)


def test_stale_build_cleanup_failure_persists_and_gc_preserves_new_preview(
    db_session_factory, monkeypatch,
) -> None:
    from types import SimpleNamespace

    from app.api.routes import webhooks
    from app.api.schemas import RunFromSourceRequest
    from app.core.deploy.jobs import DeployJobRegistry

    async def noop_source_worker(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(webhooks, "_run_container_deploy_worker", noop_source_worker)
    project_id = uuid.uuid4()
    preview_id = uuid.uuid4()
    old_name = f"pr-66-abc-{project_id.hex[:8]}-oldbuild"
    new_name = f"pr-66-abc-{project_id.hex[:8]}-newbuild"

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(PreviewDeploy(
                id=preview_id, project_id=project_id, repo_full_name="org/repo",
                pr_number=66, head_sha="abc", container_name=new_name,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                status="pending",
            ))
            await session.commit()

    asyncio.run(seed())
    state = {"fail": True}
    removed: list[str] = []
    removed_routes: list[str] = []

    async def maybe_remove(container_id: str, *, force: bool = False) -> None:
        removed.append(container_id)
        if state["fail"]:
            raise RuntimeError("provider down")

    async def spy_remove_route(route_id: str) -> None:
        removed_routes.append(route_id)

    orchestrator = AsyncMock()
    orchestrator.remove = maybe_remove
    router = AsyncMock()
    router.remove_route = spy_remove_route
    registry = cast(DeployJobRegistry, SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(
            status="succeeded",
            result={
                "container": {"id": "old-container", "name": "old-route"},
                "public_url": "https://old.example.test/",
            },
        ))
    ))
    body = RunFromSourceRequest(
        source_kind="git", git_url="https://github.com/org/repo.git",
        git_branch="abc", container_name=old_name,
    )
    asyncio.run(
        webhooks._run_preview_worker(
            registry, "job", db_session_factory, body, project_id, [],
            uuid.uuid4(), orchestrator, router, AsyncMock(), "inst-token-xyz",
            "pr-", preview_id,
        )
    )
    assert removed == ["old-container"]
    assert removed_routes == ["old-route"]

    async def read_row():
        async with db_session_factory() as session:
            row = await session.get(PreviewDeploy, preview_id)
            assert row is not None
            return (
                row.status, row.head_sha, row.container_name,
                row.container_id, row.public_url, row.closed_at,
                row.cleanup_queue,
            )

    assert asyncio.run(read_row()) == (
        "pending", "abc", new_name, None, None, None,
        [{
            "container_id": "old-container",
            "container_name": "old-route",
            "route_host": None,
        }],
    )

    state["fail"] = False

    async def sweep() -> int:
        async with db_session_factory() as session:
            return await collect_expired_previews(session, orchestrator, router)

    assert asyncio.run(sweep()) == 1
    assert removed == ["old-container", "old-container"]
    assert removed_routes == ["old-route", "old-route"]
    assert asyncio.run(read_row()) == (
        "pending", "abc", new_name, None, None, None, None
    )

    async def queue_is_sql_null() -> bool:
        async with db_session_factory() as session:
            row_id = (await session.execute(
                select(PreviewDeploy.id).where(
                    PreviewDeploy.id == preview_id,
                    PreviewDeploy.cleanup_queue.is_(None),
                )
            )).scalar_one_or_none()
            return row_id is not None

    assert asyncio.run(queue_is_sql_null()) is True


def test_sync_reconciles_legacy_case_variant_previews(
    api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, noop_router,
) -> None:
    project_id = uuid.uuid4()
    other_project = uuid.uuid4()
    captured = _stub_preview_worker(monkeypatch)
    _seed_webhook(db_session_factory, project_id, seeded_user.id)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    canonical_id = uuid.UUID("00000000-0000-0000-0000-000000000101")
    legacy_id = uuid.UUID("00000000-0000-0000-0000-000000000102")
    history_id = uuid.UUID("00000000-0000-0000-0000-000000000103")
    other_project_preview_id = uuid.UUID("00000000-0000-0000-0000-000000000104")
    other_pr_preview_id = uuid.UUID("00000000-0000-0000-0000-000000000105")
    history_closed_at = base + timedelta(minutes=1)

    async def seed() -> None:
        async with db_session_factory() as session:
            expires = datetime.now(UTC) + timedelta(hours=1)
            session.add_all([
                PreviewDeploy(
                    id=canonical_id, project_id=project_id,
                    repo_full_name="org/repo", pr_number=21, head_sha="oldcanon",
                    container_id="canonical-container",
                    container_name="pr-21-canonical", expires_at=expires,
                    status="deployed", created_at=base + timedelta(minutes=2),
                ),
                PreviewDeploy(
                    id=legacy_id, project_id=project_id,
                    repo_full_name="Org/Repo", pr_number=21, head_sha="oldlegacy",
                    container_id="legacy-container",
                    container_name="pr-21-legacy", expires_at=expires,
                    status="deployed", created_at=base,
                ),
                PreviewDeploy(
                    id=history_id, project_id=project_id,
                    repo_full_name="ORG/REPO", pr_number=21, head_sha="oldhist",
                    container_id="history-container",
                    container_name="pr-21-history", expires_at=expires,
                    status="closed", closed_at=history_closed_at,
                    created_at=base - timedelta(minutes=1),
                ),
                PreviewDeploy(
                    id=other_project_preview_id, project_id=other_project,
                    repo_full_name="org/repo", pr_number=21, head_sha="otherproj",
                    container_id="other-project-container",
                    container_name="pr-21-other-project", expires_at=expires,
                    status="deployed", created_at=base - timedelta(minutes=2),
                ),
                PreviewDeploy(
                    id=other_pr_preview_id, project_id=project_id,
                    repo_full_name="org/repo", pr_number=22, head_sha="otherpr",
                    container_id="other-pr-container",
                    container_name="pr-22-other-pr", expires_at=expires,
                    status="deployed", created_at=base - timedelta(minutes=3),
                ),
            ])
            await session.commit()

    asyncio.run(seed())
    removed_containers: list[str] = []
    removed_routes: list[str] = []

    async def spy_remove(container_id: str, *, force: bool = False) -> None:
        removed_containers.append(container_id)

    async def spy_remove_route(route_id: str) -> None:
        removed_routes.append(route_id)

    monkeypatch.setattr(fake_orchestrator, "remove", spy_remove)
    monkeypatch.setattr(noop_router, "remove_route", spy_remove_route)
    payload, _ = _pr_payload("opened", "newsha123", "feature")
    payload["repository"]["full_name"] = "ORG/REPO"
    body = json.dumps(payload, separators=(",", ":")).encode()
    response = api_client.post(
        "/webhooks/github", content=body,
        headers=_headers(payload, "pull_request", "legacy-sync"),
    )
    assert response.json() == {"status": "received"}
    assert captured.get("args") is not None
    assert sorted(removed_containers) == [
        "canonical-container", "legacy-container",
    ]
    assert sorted(removed_routes) == ["pr-21-canonical", "pr-21-legacy"]

    async def read_rows() -> tuple[list[PreviewDeploy], dict[uuid.UUID, PreviewDeploy]]:
        async with db_session_factory() as session:
            rows = (await session.execute(select(PreviewDeploy))).scalars().all()
            return rows, {row.id: row for row in rows}

    rows, by_id = asyncio.run(read_rows())
    assert len(rows) == 5
    canonical = by_id[canonical_id]
    assert canonical.repo_full_name == "org/repo"
    assert canonical.status == "pending"
    assert canonical.head_sha == "newsha123"
    assert canonical.closed_at is None
    assert canonical.container_id is None
    assert canonical.container_name is not None
    assert canonical.container_name.startswith(
        f"pr-21-newsha12-{project_id.hex[:8]}-"
    )
    legacy = by_id[legacy_id]
    assert legacy.repo_full_name == "Org/Repo"
    assert legacy.status == "closed"
    assert legacy.closed_at is not None
    assert legacy.head_sha == "oldlegacy"
    history = by_id[history_id]
    assert history.repo_full_name == "ORG/REPO"
    assert history.status == "closed"
    assert history.closed_at == history_closed_at.replace(tzinfo=None)
    assert history.head_sha == "oldhist"
    assert history.container_id == "history-container"
    other_project_preview = by_id[other_project_preview_id]
    assert other_project_preview.status == "deployed"
    assert other_project_preview.closed_at is None
    assert other_project_preview.container_id == "other-project-container"
    other_pr_preview = by_id[other_pr_preview_id]
    assert other_pr_preview.status == "deployed"
    assert other_pr_preview.closed_at is None
    assert other_pr_preview.container_id == "other-pr-container"


def test_sync_reconciles_case_variants_retryably_without_exact_row(
    api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, noop_router,
) -> None:
    project_id = uuid.uuid4()
    captured = _stub_preview_worker(monkeypatch)
    _seed_webhook(db_session_factory, project_id, seeded_user.id)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    older_id = uuid.UUID("00000000-0000-0000-0000-000000000201")
    newer_id = uuid.UUID("00000000-0000-0000-0000-000000000202")

    async def seed() -> None:
        async with db_session_factory() as session:
            expires = datetime.now(UTC) + timedelta(hours=1)
            session.add_all([
                PreviewDeploy(
                    id=older_id, project_id=project_id,
                    repo_full_name="Org/Repo", pr_number=21, head_sha="oldera",
                    container_id="older-container",
                    container_name="pr-21-older", expires_at=expires,
                    status="deployed", created_at=base,
                ),
                PreviewDeploy(
                    id=newer_id, project_id=project_id,
                    repo_full_name="ORG/REPO", pr_number=21, head_sha="newerb",
                    container_id="newer-container",
                    container_name="pr-21-newer", expires_at=expires,
                    status="deployed", created_at=base + timedelta(minutes=1),
                ),
            ])
            await session.commit()

    asyncio.run(seed())
    state = {"fail": True}
    removed_containers: list[str] = []

    async def maybe_remove(container_id: str, *, force: bool = False) -> None:
        removed_containers.append(container_id)
        if container_id == "newer-container" and state["fail"]:
            raise RuntimeError("provider down")

    async def spy_remove_route(route_id: str) -> None:
        return None

    monkeypatch.setattr(fake_orchestrator, "remove", maybe_remove)
    monkeypatch.setattr(noop_router, "remove_route", spy_remove_route)
    payload, body = _pr_payload("opened", "newsha123", "feature")
    first = api_client.post(
        "/webhooks/github", content=body,
        headers=_headers(payload, "pull_request", "legacy-sync-retry-1"),
    )
    assert first.json() == {"status": "failed"}
    assert "args" not in captured
    assert removed_containers == ["older-container", "newer-container"]

    async def read_pair() -> tuple[PreviewDeploy, PreviewDeploy]:
        async with db_session_factory() as session:
            older = await session.get(PreviewDeploy, older_id)
            newer = await session.get(PreviewDeploy, newer_id)
            assert older is not None and newer is not None
            return older, newer

    older, newer = asyncio.run(read_pair())
    assert older.status == "closed"
    assert newer.status == "close_pending"
    assert newer.closed_at is None

    state["fail"] = False

    async def sweep() -> int:
        async with db_session_factory() as session:
            return await collect_expired_previews(
                session, fake_orchestrator, noop_router
            )

    assert asyncio.run(sweep()) == 1
    older, newer = asyncio.run(read_pair())
    assert newer.status == "closed"
    assert newer.closed_at is not None

    second = api_client.post(
        "/webhooks/github", content=body,
        headers=_headers(payload, "pull_request", "legacy-sync-retry-1"),
    )
    assert second.json() == {"status": "received"}
    assert captured.get("args") is not None
    older, newer = asyncio.run(read_pair())
    assert older.repo_full_name == "org/repo"
    assert older.status == "pending"
    assert older.head_sha == "newsha123"
    assert newer.repo_full_name == "ORG/REPO"
    assert newer.status == "closed"
    assert newer.closed_at is not None
    captured.clear()
    third = api_client.post(
        "/webhooks/github", content=body,
        headers=_headers(payload, "pull_request", "legacy-sync-retry-1"),
    )
    assert third.json() == {"status": "duplicate"}
    assert "args" not in captured


def test_token_failure_reconciles_legacy_case_variant_previews(
    api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, noop_router,
) -> None:
    project_id = uuid.uuid4()
    other_project = uuid.uuid4()
    _seed_webhook(db_session_factory, project_id, seeded_user.id)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    target_id = uuid.UUID("00000000-0000-0000-0000-000000000301")
    superseded_id = uuid.UUID("00000000-0000-0000-0000-000000000302")
    history_id = uuid.UUID("00000000-0000-0000-0000-000000000303")
    other_project_preview_id = uuid.UUID("00000000-0000-0000-0000-000000000304")
    history_closed_at = base + timedelta(minutes=1)

    async def failing_token(session, project_id, **kwargs) -> str:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr("app.api.routes.webhooks.installation_token", failing_token)

    async def seed() -> None:
        async with db_session_factory() as session:
            expires = datetime.now(UTC) + timedelta(hours=1)
            session.add_all([
                PreviewDeploy(
                    id=target_id, project_id=project_id,
                    repo_full_name="ORG/REPO", pr_number=21, head_sha="targetsha",
                    container_id="target-container",
                    container_name="pr-21-target", expires_at=expires,
                    status="deployed", created_at=base,
                ),
                PreviewDeploy(
                    id=superseded_id, project_id=project_id,
                    repo_full_name="Org/Repo", pr_number=21, head_sha="superseded",
                    container_id="superseded-container",
                    container_name="pr-21-superseded", expires_at=expires,
                    status="deployed", created_at=base + timedelta(minutes=1),
                ),
                PreviewDeploy(
                    id=history_id, project_id=project_id,
                    repo_full_name="org/Repo", pr_number=21, head_sha="oldhist",
                    container_id="history-container",
                    container_name="pr-21-history", expires_at=expires,
                    status="closed", closed_at=history_closed_at,
                    created_at=base - timedelta(minutes=1),
                ),
                PreviewDeploy(
                    id=other_project_preview_id, project_id=other_project,
                    repo_full_name="org/repo", pr_number=21, head_sha="otherproj",
                    container_id="other-project-container",
                    container_name="pr-21-other-project", expires_at=expires,
                    status="deployed", created_at=base - timedelta(minutes=2),
                ),
            ])
            await session.commit()

    asyncio.run(seed())
    removed_containers: list[str] = []

    async def spy_remove(container_id: str, *, force: bool = False) -> None:
        removed_containers.append(container_id)

    async def spy_remove_route(route_id: str) -> None:
        return None

    monkeypatch.setattr(fake_orchestrator, "remove", spy_remove)
    monkeypatch.setattr(noop_router, "remove_route", spy_remove_route)
    payload, body = _pr_payload("opened", "aaaabbbbcccc", "feature")
    response = api_client.post(
        "/webhooks/github", content=body,
        headers=_headers(payload, "pull_request", "legacy-token-fail"),
    )
    assert response.status_code == 503
    assert response.json()["status"] == "failed"
    assert removed_containers == ["superseded-container"]

    async def read_rows() -> tuple[list[PreviewDeploy], dict[uuid.UUID, PreviewDeploy]]:
        async with db_session_factory() as session:
            rows = (await session.execute(select(PreviewDeploy))).scalars().all()
            return rows, {row.id: row for row in rows}

    rows, by_id = asyncio.run(read_rows())
    assert len(rows) == 4
    target = by_id[target_id]
    assert target.repo_full_name == "org/repo"
    assert target.status == "failed"
    assert target.closed_at is None
    superseded = by_id[superseded_id]
    assert superseded.repo_full_name == "Org/Repo"
    assert superseded.status == "closed"
    assert superseded.closed_at is not None
    history = by_id[history_id]
    assert history.repo_full_name == "org/Repo"
    assert history.status == "closed"
    assert history.closed_at == history_closed_at.replace(tzinfo=None)
    assert history.container_id == "history-container"
    other_project_preview = by_id[other_project_preview_id]
    assert other_project_preview.status == "deployed"
    assert other_project_preview.closed_at is None
    assert other_project_preview.container_id == "other-project-container"


def test_token_failure_preserves_close_pending_target_and_closed_history(
    api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, noop_router,
) -> None:
    project_id = uuid.uuid4()
    _seed_webhook(db_session_factory, project_id, seeded_user.id)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    close_pending_id = uuid.UUID("00000000-0000-0000-0000-000000000401")
    history_id = uuid.UUID("00000000-0000-0000-0000-000000000402")
    history_closed_at = base + timedelta(minutes=1)

    async def failing_token(session, project_id, **kwargs) -> str:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr("app.api.routes.webhooks.installation_token", failing_token)

    async def seed() -> None:
        async with db_session_factory() as session:
            expires = datetime.now(UTC) + timedelta(hours=1)
            session.add_all([
                PreviewDeploy(
                    id=close_pending_id, project_id=project_id,
                    repo_full_name="org/repo", pr_number=21, head_sha="pendingsha",
                    container_id="pending-container",
                    container_name="pr-21-pending", expires_at=expires,
                    status="close_pending", created_at=base,
                ),
                PreviewDeploy(
                    id=history_id, project_id=project_id,
                    repo_full_name="ORG/REPO", pr_number=21, head_sha="oldhist",
                    container_id="history-container",
                    container_name="pr-21-history", expires_at=expires,
                    status="closed", closed_at=history_closed_at,
                    created_at=base - timedelta(minutes=1),
                ),
            ])
            await session.commit()

    asyncio.run(seed())
    removed_containers: list[str] = []
    removed_routes: list[str] = []

    async def spy_remove(container_id: str, *, force: bool = False) -> None:
        removed_containers.append(container_id)

    async def spy_remove_route(route_id: str) -> None:
        removed_routes.append(route_id)

    monkeypatch.setattr(fake_orchestrator, "remove", spy_remove)
    monkeypatch.setattr(noop_router, "remove_route", spy_remove_route)
    payload, body = _pr_payload("reopened", "newsha123", "feature")
    response = api_client.post(
        "/webhooks/github", content=body,
        headers=_headers(payload, "pull_request", "token-fail-close-pending"),
    )
    assert response.status_code == 503
    assert response.json()["status"] == "failed"
    assert removed_containers == []
    assert removed_routes == []

    async def read_rows() -> tuple[PreviewDeploy, PreviewDeploy]:
        async with db_session_factory() as session:
            pending = await session.get(PreviewDeploy, close_pending_id)
            history = await session.get(PreviewDeploy, history_id)
            assert pending is not None and history is not None
            return pending, history

    pending, history = asyncio.run(read_rows())
    assert pending.repo_full_name == "org/repo"
    assert pending.status == "close_pending"
    assert pending.closed_at is None
    assert pending.container_id == "pending-container"
    assert pending.head_sha == "pendingsha"
    assert history.repo_full_name == "ORG/REPO"
    assert history.status == "closed"
    assert history.closed_at == history_closed_at.replace(tzinfo=None)
    assert history.container_id == "history-container"
    assert history.head_sha == "oldhist"

    async def sweep() -> int:
        async with db_session_factory() as session:
            return await collect_expired_previews(
                session, fake_orchestrator, noop_router
            )

    assert asyncio.run(sweep()) == 1
    assert removed_containers == ["pending-container"]
    assert removed_routes == ["pr-21-pending"]
    pending, history = asyncio.run(read_rows())
    assert pending.status == "closed"
    assert pending.closed_at is not None
    assert history.repo_full_name == "ORG/REPO"
    assert history.status == "closed"
    assert history.closed_at == history_closed_at.replace(tzinfo=None)
    assert history.container_id == "history-container"


def test_token_failure_keeps_closed_canonical_and_open_variant_without_collision(
    api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, noop_router,
) -> None:
    project_id = uuid.uuid4()
    _seed_webhook(db_session_factory, project_id, seeded_user.id)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    closed_id = uuid.UUID("00000000-0000-0000-0000-000000000501")
    open_id = uuid.UUID("00000000-0000-0000-0000-000000000502")
    closed_at = base + timedelta(minutes=1)

    async def failing_token(session, project_id, **kwargs) -> str:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr("app.api.routes.webhooks.installation_token", failing_token)

    async def seed() -> None:
        async with db_session_factory() as session:
            expires = datetime.now(UTC) + timedelta(hours=1)
            session.add_all([
                PreviewDeploy(
                    id=closed_id, project_id=project_id,
                    repo_full_name="org/repo", pr_number=21, head_sha="closedsha",
                    container_id="closed-container",
                    container_name="pr-21-closed", expires_at=expires,
                    status="closed", closed_at=closed_at,
                    created_at=base - timedelta(minutes=1),
                ),
                PreviewDeploy(
                    id=open_id, project_id=project_id,
                    repo_full_name="Org/Repo", pr_number=21, head_sha="opensha",
                    container_id="open-container",
                    container_name="pr-21-open", expires_at=expires,
                    status="deployed", created_at=base,
                ),
            ])
            await session.commit()

    asyncio.run(seed())
    removed_containers: list[str] = []
    removed_routes: list[str] = []

    async def spy_remove(container_id: str, *, force: bool = False) -> None:
        removed_containers.append(container_id)

    async def spy_remove_route(route_id: str) -> None:
        removed_routes.append(route_id)

    monkeypatch.setattr(fake_orchestrator, "remove", spy_remove)
    monkeypatch.setattr(noop_router, "remove_route", spy_remove_route)
    payload, body = _pr_payload("opened", "newsha123", "feature")
    response = api_client.post(
        "/webhooks/github", content=body,
        headers=_headers(payload, "pull_request", "token-fail-closed-canonical"),
    )
    assert response.status_code == 503
    assert response.json()["status"] == "failed"
    assert removed_containers == []
    assert removed_routes == []

    async def read_rows() -> tuple[PreviewDeploy, PreviewDeploy]:
        async with db_session_factory() as session:
            closed = await session.get(PreviewDeploy, closed_id)
            opened = await session.get(PreviewDeploy, open_id)
            assert closed is not None and opened is not None
            return closed, opened

    closed, opened = asyncio.run(read_rows())
    assert closed.repo_full_name == "org/repo"
    assert closed.status == "closed"
    assert closed.closed_at == closed_at.replace(tzinfo=None)
    assert closed.container_id == "closed-container"
    assert closed.head_sha == "closedsha"
    assert opened.repo_full_name == "Org/Repo"
    assert opened.status == "failed"
    assert opened.closed_at is None
    assert opened.container_id == "open-container"
    assert opened.head_sha == "opensha"


def _seed_marker_delivery(
    api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, delivery_id: str, state: dict[str, bool],
) -> tuple[uuid.UUID, dict, bytes, dict[str, str], dict[str, object]]:
    project_id = uuid.uuid4()
    captured = _stub_preview_worker(monkeypatch)
    _seed_webhook(db_session_factory, project_id, seeded_user.id)

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(PreviewDeploy(
                project_id=project_id, repo_full_name="org/repo", pr_number=21,
                head_sha="oldsha", container_id="old-container",
                container_name="pr-21-oldsha",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                status="deployed",
            ))
            await session.commit()

    async def maybe_remove(container_id: str, *, force: bool = False) -> None:
        if state["fail"]:
            raise RuntimeError("provider down")

    asyncio.run(seed())
    monkeypatch.setattr(fake_orchestrator, "remove", maybe_remove)
    payload, body = _pr_payload("synchronize", "newsha123", "feature")
    headers = _headers(payload, "pull_request", delivery_id)
    first = api_client.post("/webhooks/github", content=body, headers=headers)
    assert first.json() == {"status": "failed"}
    assert "args" not in captured
    return project_id, payload, body, headers, captured


def test_same_id_retry_after_pre_schedule_cleanup_failure_schedules_once(
    api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, noop_router,
):
    state = {"fail": True}
    _, _, body, headers, captured = _seed_marker_delivery(
        api_client, db_session_factory, seeded_user, monkeypatch,
        fake_orchestrator, "retry-cleanup", state,
    )

    async def read_state() -> tuple[GitHubWebhookDelivery, PreviewDeploy]:
        async with db_session_factory() as session:
            delivery = (await session.execute(
                select(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id == "retry-cleanup"
                )
            )).scalar_one()
            preview = (await session.execute(
                select(PreviewDeploy).where(PreviewDeploy.pr_number == 21)
            )).scalar_one()
            return delivery, preview

    delivery, preview = asyncio.run(read_state())
    assert delivery.status == "failed"
    assert delivery.error == "Preview cleanup is still pending"
    assert delivery.retry_head_sha == "newsha123"
    assert delivery.branch == ""
    assert preview.status == "close_pending"
    state["fail"] = False
    second = api_client.post("/webhooks/github", content=body, headers=headers)
    assert second.json() == {"status": "received"}
    assert captured.get("args") is not None
    assert captured.get("spawn_count") == 1
    delivery, preview = asyncio.run(read_state())
    assert delivery.status == "received"
    assert delivery.error is None
    assert delivery.retry_head_sha is None
    assert delivery.branch == ""
    assert preview.status == "pending"
    assert preview.head_sha == "newsha123"


def test_same_id_retry_token_failure_preserves_marker_and_preview_state(
    api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, noop_router,
):
    state = {"fail": True}
    _, _, body, headers, captured = _seed_marker_delivery(
        api_client, db_session_factory, seeded_user, monkeypatch,
        fake_orchestrator, "retry-token-failure", state,
    )
    state["fail"] = False

    async def failing_token(session, project_id, **kwargs) -> str:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr("app.api.routes.webhooks.installation_token", failing_token)
    failed = api_client.post("/webhooks/github", content=body, headers=headers)
    assert failed.status_code == 503 and failed.json()["status"] == "failed"
    assert "args" not in captured

    async def read_failed_state() -> tuple[GitHubWebhookDelivery, PreviewDeploy]:
        async with db_session_factory() as session:
            delivery = (await session.execute(
                select(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id == "retry-token-failure"
                )
            )).scalar_one()
            preview = (await session.execute(
                select(PreviewDeploy).where(PreviewDeploy.pr_number == 21)
            )).scalar_one()
            return delivery, preview

    delivery, preview = asyncio.run(read_failed_state())
    assert delivery.status == "failed"
    assert delivery.error == "Preview cleanup is still pending"
    assert delivery.retry_head_sha == "newsha123"
    assert delivery.branch == ""
    assert preview.status == "close_pending"

    _stub_preview_worker(monkeypatch)
    retried = api_client.post("/webhooks/github", content=body, headers=headers)
    assert retried.json() == {"status": "received"}
    delivery, preview = asyncio.run(read_failed_state())
    assert delivery.status == "received"
    assert delivery.error is None
    assert delivery.retry_head_sha is None
    assert preview.status == "pending"


def test_same_id_retry_is_duplicate_after_newer_build(
    api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, noop_router,
):
    state = {"fail": True}
    project_id, _, original_body, headers, captured = _seed_marker_delivery(
        api_client, db_session_factory, seeded_user, monkeypatch,
        fake_orchestrator, "old-delivery", state,
    )
    state["fail"] = False
    newer_payload, newer_body = _pr_payload("synchronize", "newersha", "feature")
    newer = api_client.post(
        "/webhooks/github", content=newer_body,
        headers=_headers(newer_payload, "pull_request", "newer-delivery"),
    )
    assert newer.json() == {"status": "received"}
    captured.clear()
    replayed = api_client.post(
        "/webhooks/github", content=original_body, headers=headers
    )
    assert replayed.json() == {"status": "duplicate"}
    assert "args" not in captured

    async def read_preview() -> PreviewDeploy:
        async with db_session_factory() as session:
            return (await session.execute(
                select(PreviewDeploy).where(PreviewDeploy.project_id == project_id)
            )).scalar_one()

    preview = asyncio.run(read_preview())
    assert preview.head_sha == "newersha"


def test_same_id_retry_is_duplicate_after_actual_pr_closure(
    api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, noop_router,
):
    state = {"fail": True}
    project_id, _, closed_original_body, headers, captured = _seed_marker_delivery(
        api_client, db_session_factory, seeded_user, monkeypatch,
        fake_orchestrator, "closed-old", state,
    )
    state["fail"] = False
    closed_payload, closed_body = _pr_payload("closed", "newsha123", "feature")
    closed = api_client.post(
        "/webhooks/github", content=closed_body,
        headers=_headers(closed_payload, "pull_request", "close-delivery"),
    )
    assert closed.json() == {"status": "received"}
    captured.clear()
    replayed = api_client.post(
        "/webhooks/github", content=closed_original_body, headers=headers
    )
    assert replayed.json() == {"status": "duplicate"}
    assert "args" not in captured

    async def read_preview() -> PreviewDeploy:
        async with db_session_factory() as session:
            return (await session.execute(
                select(PreviewDeploy).where(PreviewDeploy.project_id == project_id)
            )).scalar_one()

    preview = asyncio.run(read_preview())
    assert preview.status == "closed"
    assert preview.closed_at is not None


def test_same_id_retry_rejects_changed_head_identity(
    api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, noop_router,
):
    state = {"fail": True}
    _, _, _, _unused_headers, captured = _seed_marker_delivery(
        api_client, db_session_factory, seeded_user, monkeypatch,
        fake_orchestrator, "head-identity", state,
    )
    state["fail"] = False
    changed_payload, changed_body = _pr_payload("synchronize", "othersha", "feature")
    changed_headers = _headers(changed_payload, "pull_request", "head-identity")
    replayed = api_client.post(
        "/webhooks/github", content=changed_body, headers=changed_headers
    )
    assert replayed.json() == {"status": "duplicate"}
    assert "args" not in captured

    async def read_delivery() -> GitHubWebhookDelivery:
        async with db_session_factory() as session:
            return (await session.execute(
                select(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id == "head-identity"
                )
            )).scalar_one()

    delivery = asyncio.run(read_delivery())
    assert delivery.status == "failed"
    assert delivery.retry_head_sha == "newsha123"
    assert delivery.branch == ""


@pytest.mark.parametrize("head_sha", ["", "a" * 65])
def test_same_id_retry_invalid_head_sha_does_not_mark_retryable(
    head_sha, api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, noop_router,
):
    project_id = uuid.uuid4()
    captured = _stub_preview_worker(monkeypatch)
    _seed_webhook(db_session_factory, project_id, seeded_user.id)

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(PreviewDeploy(
                project_id=project_id, repo_full_name="org/repo", pr_number=21,
                head_sha="oldsha", container_id="old-container",
                container_name="pr-21-oldsha",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                status="deployed",
            ))
            await session.commit()

    async def maybe_remove(container_id: str, *, force: bool = False) -> None:
        raise RuntimeError("provider down")

    asyncio.run(seed())
    monkeypatch.setattr(fake_orchestrator, "remove", maybe_remove)
    payload, body = _pr_payload("synchronize", head_sha, "feature")
    headers = _headers(payload, "pull_request", "invalid-head-marker")
    first = api_client.post("/webhooks/github", content=body, headers=headers)
    assert first.json() == {"status": "failed"}
    assert "args" not in captured

    async def read_state() -> tuple[GitHubWebhookDelivery, PreviewDeploy]:
        async with db_session_factory() as session:
            delivery = (await session.execute(
                select(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id == "invalid-head-marker"
                )
            )).scalar_one()
            preview = (await session.execute(
                select(PreviewDeploy).where(PreviewDeploy.pr_number == 21)
            )).scalar_one()
            return delivery, preview

    delivery, preview = asyncio.run(read_state())
    assert delivery.status == "failed"
    assert delivery.error == "Preview cleanup is still pending"
    assert delivery.retry_head_sha is None
    assert delivery.branch == ""
    assert preview.status == "close_pending"
    replayed = api_client.post("/webhooks/github", content=body, headers=headers)
    assert replayed.json() == {"status": "duplicate"}
    assert "args" not in captured


def test_concurrent_same_id_retries_schedule_only_once(
    api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, noop_router,
):
    from app.api.routes import webhooks

    state = {"fail": True}
    _, _, body, headers, captured = _seed_marker_delivery(
        api_client, db_session_factory, seeded_user, monkeypatch,
        fake_orchestrator, "race-delivery", state,
    )
    state["fail"] = False
    started = threading.Event()
    release = threading.Event()
    first_call = {"claimed": False}
    original_enqueue = webhooks._enqueue_preview
    call_lock = threading.Lock()

    async def blocking_enqueue(*args, **kwargs):
        with call_lock:
            is_first = not first_call["claimed"]
            if is_first:
                first_call["claimed"] = True
        if is_first:
            started.set()
            await asyncio.to_thread(release.wait, 5)
        return await original_enqueue(*args, **kwargs)

    monkeypatch.setattr(webhooks, "_enqueue_preview", blocking_enqueue)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(
            api_client.post, "/webhooks/github", content=body, headers=headers
        )
        assert started.wait(5)
        second = executor.submit(
            api_client.post, "/webhooks/github", content=body, headers=headers
        )
        try:
            time.sleep(0.2)
            release.set()
            responses = [first.result(timeout=10), second.result(timeout=10)]
        finally:
            release.set()
    statuses = [response.json() for response in responses]
    assert statuses.count({"status": "received"}) == 1
    assert statuses.count({"status": "duplicate"}) == 1
    assert captured.get("spawn_count") == 1

    async def read_delivery() -> GitHubWebhookDelivery:
        async with db_session_factory() as session:
            return (await session.execute(
                select(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id == "race-delivery"
                )
            )).scalar_one()

    delivery = asyncio.run(read_delivery())
    assert delivery.status == "received"
    assert delivery.error is None
    assert delivery.retry_head_sha is None
    assert delivery.branch == ""


def test_cleanup_failure_marker_only_for_pre_schedule_teardown(
    api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, noop_router,
):
    project_id = uuid.uuid4()
    _stub_preview_worker(monkeypatch)
    _seed_webhook(db_session_factory, project_id, seeded_user.id)

    async def over_quota(*args, **kwargs) -> None:
        raise TeamComputeQuotaExceededError(
            "Team compute quota exceeded for running containers"
        )

    monkeypatch.setattr(
        "app.api.routes.webhooks.enforce_team_compute_capacity", over_quota
    )
    quota_payload, quota_body = _pr_payload("opened", "quotasha", "feature")
    quota = api_client.post(
        "/webhooks/github", content=quota_body,
        headers=_headers(quota_payload, "pull_request", "quota-not-retryable"),
    )
    assert quota.json() == {"status": "failed"}
    closed_payload, closed_body = _pr_payload("closed", "quotasha", "feature")
    closed = api_client.post(
        "/webhooks/github", content=closed_body,
        headers=_headers(closed_payload, "pull_request", "closed-not-retryable"),
    )
    assert closed.json() == {"status": "received"}

    async def read_receipts() -> dict[str, GitHubWebhookDelivery]:
        async with db_session_factory() as session:
            rows = (await session.execute(
                select(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id.in_(
                        ["quota-not-retryable", "closed-not-retryable"]
                    )
                )
            )).scalars().all()
            return {row.delivery_id: row for row in rows}

    receipts = asyncio.run(read_receipts())
    assert receipts["quota-not-retryable"].status == "failed"
    assert receipts["quota-not-retryable"].retry_head_sha is None
    assert receipts["quota-not-retryable"].branch == ""
    assert receipts["closed-not-retryable"].status in {"closed", "close_pending"}
    assert receipts["closed-not-retryable"].retry_head_sha is None
    column = GitHubWebhookDelivery.__table__.c.retry_head_sha
    assert column.nullable
    assert column.type.length == 64


def _seed_revocable_preview(db_session_factory, seeded_user):
    from app.core.projects.repository import get_personal_project_id

    async def seed():
        async with db_session_factory() as session:
            user = await session.get(User, seeded_user.id)
            assert user is not None
            project_id = await get_personal_project_id(session, user)
            row = PreviewDeploy(
                project_id=project_id, repo_full_name="org/repo", pr_number=41,
                head_sha="cafe", container_id="preview-container",
                container_name="pr-41-cafe",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                status="deployed",
            )
            session.add(row)
            await session.commit()
            return project_id, row.id

    return asyncio.run(seed())


def test_manual_revoke_returns_authoritative_closed_state(
    api_client, db_session_factory, seeded_user, fake_orchestrator, noop_router
):
    project_id, preview_id = _seed_revocable_preview(db_session_factory, seeded_user)
    response = api_client.delete(f"/api/projects/{project_id}/previews/{preview_id}")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "closed" and body["closed_at"] is not None
    listed = api_client.get(f"/api/projects/{project_id}/previews").json()
    assert next(row for row in listed if row["id"] == str(preview_id))["status"] == "closed"


def test_manual_revoke_cleanup_failure_returns_close_pending_then_gc_closes(
    api_client, db_session_factory, seeded_user, monkeypatch,
    fake_orchestrator, noop_router,
):
    project_id, preview_id = _seed_revocable_preview(db_session_factory, seeded_user)
    state = {"fail": True}
    original_remove = fake_orchestrator.remove

    async def flaky_remove(container_id: str, *, force: bool = False) -> None:
        if state["fail"]:
            raise RuntimeError("provider down")
        await original_remove(container_id, force=force)

    monkeypatch.setattr(fake_orchestrator, "remove", flaky_remove)
    response = api_client.delete(f"/api/projects/{project_id}/previews/{preview_id}")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "close_pending" and body["closed_at"] is None
    listed = api_client.get(f"/api/projects/{project_id}/previews").json()
    assert next(row for row in listed if row["id"] == str(preview_id))["status"] == "close_pending"

    state["fail"] = False

    async def sweep() -> int:
        async with db_session_factory() as session:
            return await collect_expired_previews(session, fake_orchestrator, noop_router)

    assert asyncio.run(sweep()) == 1
    listed = api_client.get(f"/api/projects/{project_id}/previews").json()
    closed = next(row for row in listed if row["id"] == str(preview_id))
    assert closed["status"] == "closed" and closed["closed_at"] is not None
