"""Tests for the DB-backed deploy job registry and /api/deploys/active."""

from __future__ import annotations

import asyncio
import importlib
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.containers.fake_orchestrator import FakeContainerOrchestrator
from app.core.deploy.jobs import (
    ABANDONED_JOB_ERROR,
    JOB_HEARTBEAT_STALE_SECONDS,
    OUTCOME_RETENTION_HOURS,
    TERMINAL_JOB_TTL,
    DeployJob,
    DeployJobRegistry,
    _as_utc,
    classify_deploy_error,
    fail_stale_jobs,
    run_job_heartbeat_loop,
    run_stale_job_sweeper,
)
from app.core.exceptions import (
    ImageBuildError,
    NeedsBuildOverrideError,
    ProjectAccessDeniedError,
    ProviderConnectionError,
)
from app.db.models import DeployJobRecord, DeploymentRecord, User

PROJECT_ID = uuid.uuid4()
USER_ID = uuid.uuid4()


@pytest_asyncio.fixture
async def registry(
    db_session_factory: async_sessionmaker[AsyncSession],
) -> DeployJobRegistry:
    return DeployJobRegistry(db_session_factory)


async def _job(registry: DeployJobRegistry, **overrides: Any) -> DeployJob:
    params: dict[str, Any] = {
        "kind": "container",
        "project_id": PROJECT_ID,
        "user_id": USER_ID,
        "name": "web",
        "source_label": "nginx:alpine",
    }
    params.update(overrides)
    return await registry.create(**params)


async def test_create_defaults_and_active_scope(registry: DeployJobRegistry) -> None:
    job = await _job(registry)
    assert job.status == "in_progress"
    assert job.phase == "queued"
    assert job.services == []
    active = await registry.active(project_ids={PROJECT_ID})
    assert [item.job_id for item in active] == [job.job_id]
    assert await registry.active(project_ids={uuid.uuid4()}) == []


async def test_renew_heartbeats_updates_only_local_active_jobs(
    registry: DeployJobRegistry,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    local = await _job(registry)
    remote = await _job(registry)
    terminal = await _job(registry)
    registry._tasks[local.job_id] = asyncio.create_task(asyncio.sleep(60))
    registry._tasks[terminal.job_id] = asyncio.create_task(asyncio.sleep(60))
    old = datetime.now(UTC) - timedelta(minutes=5)
    async with db_session_factory() as session:
        for job_id in (local.job_id, remote.job_id, terminal.job_id):
            row = await session.get(DeployJobRecord, job_id)
            assert row is not None
            row.heartbeat_at = old
        terminal_row = await session.get(DeployJobRecord, terminal.job_id)
        assert terminal_row is not None
        terminal_row.status = "succeeded"
        await session.commit()
    now = datetime.now(UTC)
    try:
        assert await registry.renew_heartbeats(now=now) == 1
    finally:
        await registry.cancel_all()
    async with db_session_factory() as session:
        local_row = await session.get(DeployJobRecord, local.job_id)
        remote_row = await session.get(DeployJobRecord, remote.job_id)
        terminal_row = await session.get(DeployJobRecord, terminal.job_id)
        assert local_row is not None
        assert remote_row is not None
        assert terminal_row is not None
        assert local_row.heartbeat_at is not None
        assert _as_utc(local_row.heartbeat_at) == now
        assert remote_row.heartbeat_at is not None
        assert _as_utc(remote_row.heartbeat_at) == old
        assert terminal_row.heartbeat_at is not None
        assert _as_utc(terminal_row.heartbeat_at) == old


async def test_fail_stale_jobs_reaps_only_expired_heartbeats(
    registry: DeployJobRegistry,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    stale = await _job(registry)
    healthy = await _job(registry)
    boundary = await _job(registry)
    now = datetime.now(UTC)
    async with db_session_factory() as session:
        stale_row = await session.get(DeployJobRecord, stale.job_id)
        healthy_row = await session.get(DeployJobRecord, healthy.job_id)
        boundary_row = await session.get(DeployJobRecord, boundary.job_id)
        assert stale_row is not None
        assert healthy_row is not None
        assert boundary_row is not None
        stale_row.heartbeat_at = now - timedelta(
            seconds=JOB_HEARTBEAT_STALE_SECONDS + 1
        )
        healthy_row.heartbeat_at = now - timedelta(seconds=1)
        healthy_row.created_at = now - timedelta(hours=2)
        boundary_row.heartbeat_at = now - timedelta(
            seconds=JOB_HEARTBEAT_STALE_SECONDS
        )
        await session.commit()
    assert await fail_stale_jobs(db_session_factory, now=now) == 1
    stale_after = await registry.get(stale.job_id)
    healthy_after = await registry.get(healthy.job_id)
    boundary_after = await registry.get(boundary.job_id)
    assert stale_after is not None
    assert healthy_after is not None
    assert boundary_after is not None
    assert stale_after.status == "failed"
    assert stale_after.error == ABANDONED_JOB_ERROR
    assert stale_after.finished_at is not None
    assert healthy_after.status == "in_progress"
    assert healthy_after.finished_at is None
    assert boundary_after.status == "in_progress"
    assert boundary_after.finished_at is None


async def test_fail_stale_jobs_does_not_overwrite_terminal_rows(
    registry: DeployJobRegistry,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    job = await _job(registry)
    await registry.complete_success(job.job_id, {"ok": True})
    now = datetime.now(UTC)
    async with db_session_factory() as session:
        row = await session.get(DeployJobRecord, job.job_id)
        assert row is not None
        row.heartbeat_at = now - timedelta(seconds=JOB_HEARTBEAT_STALE_SECONDS + 1)
        await session.commit()
    assert await fail_stale_jobs(db_session_factory, now=now) == 0
    after = await registry.get(job.job_id)
    assert after is not None
    assert after.status == "succeeded"
    assert after.result == {"ok": True}
    assert after.error is None


async def test_terminal_update_cannot_overwrite_stale_failure(
    registry: DeployJobRegistry,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    job = await _job(registry, kind="stack", services=["web", "api"])
    now = datetime.now(UTC)
    async with db_session_factory() as session:
        row = await session.get(DeployJobRecord, job.job_id)
        assert row is not None
        row.heartbeat_at = now - timedelta(seconds=JOB_HEARTBEAT_STALE_SECONDS + 1)
        await session.commit()
    assert await fail_stale_jobs(db_session_factory, now=now) == 1
    await registry.complete_success(job.job_id, {"ok": True})
    await registry.complete_failure(job.job_id, {"code": "other"})
    await registry.set_phase(job.job_id, "too-late")
    await registry.set_services(job.job_id, ["other"])
    await registry.set_service_state(job.job_id, "web", "running")
    after = await registry.get(job.job_id)
    assert after is not None
    assert after.status == "failed"
    assert after.error == ABANDONED_JOB_ERROR
    assert after.result is None
    assert after.phase == "queued"
    assert [(service.name, service.state) for service in after.services] == [
        ("web", "pending"),
        ("api", "pending"),
    ]
    assert after.finished_at == now


async def test_heartbeat_loop_survives_errors_and_stops_when_cancelled(
    registry: DeployJobRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    recovered = asyncio.Event()

    async def flaky_renew(*, now: datetime | None = None) -> int:
        nonlocal attempts
        _ = now
        attempts += 1
        if attempts == 1:
            raise RuntimeError("database unavailable")
        recovered.set()
        return 0

    monkeypatch.setattr(registry, "renew_heartbeats", flaky_renew)
    task = asyncio.create_task(run_job_heartbeat_loop(registry, interval=0.01))
    try:
        await asyncio.wait_for(recovered.wait(), timeout=1)
        assert attempts >= 2
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_stale_sweeper_loop_fails_stale_job_and_stops_when_cancelled(
    registry: DeployJobRegistry,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale = await _job(registry)
    now = datetime.now(UTC)
    async with db_session_factory() as session:
        row = await session.get(DeployJobRecord, stale.job_id)
        assert row is not None
        row.heartbeat_at = now - timedelta(seconds=JOB_HEARTBEAT_STALE_SECONDS + 1)
        await session.commit()
    swept = asyncio.Event()
    original_fail_stale_jobs = fail_stale_jobs

    async def signaling_fail_stale_jobs(*args: Any, **kwargs: Any) -> int:
        count = await original_fail_stale_jobs(*args, **kwargs)
        swept.set()
        return count

    monkeypatch.setattr(
        "app.core.deploy.jobs.fail_stale_jobs", signaling_fail_stale_jobs
    )
    task = asyncio.create_task(
        run_stale_job_sweeper(db_session_factory, interval=60)
    )
    try:
        await asyncio.wait_for(swept.wait(), timeout=1)
        failed = await registry.get(stale.job_id)
        assert failed is not None
        assert failed.status == "failed"
        assert failed.error == ABANDONED_JOB_ERROR
        assert failed.finished_at is not None
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_lifespan_starts_heartbeat_without_loops_and_sweeper_only_on_scheduler(
    monkeypatch: pytest.MonkeyPatch,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from app.core.containers.orchestrator import ContainerOrchestrator

    app_module = importlib.import_module("app.api.app")

    calls: list[str] = []
    stopped: list[str] = []

    async def fake_heartbeat(registry: DeployJobRegistry, *, interval: float = 15) -> None:
        _ = registry, interval
        calls.append("heartbeat")
        try:
            await asyncio.sleep(3600)
        finally:
            stopped.append("heartbeat")

    async def fake_sweeper(factory: Any, *, interval: float = 15) -> None:
        _ = factory, interval
        calls.append("sweep")
        try:
            await asyncio.sleep(3600)
        finally:
            stopped.append("sweep")

    async def fake_admin(session: Any) -> None:
        _ = session

    async def noop_database() -> None:
        return None

    class EmptySessionContext:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *args: object) -> bool:
            return False

    def factory() -> EmptySessionContext:
        return EmptySessionContext()

    async def fake_monitor() -> None:
        return None

    monkeypatch.setattr("app.e2e_support.ensure_e2e_database", noop_database)
    monkeypatch.setattr("app.core.auth.bootstrap.ensure_admin_user", fake_admin)
    monkeypatch.setattr("app.api.deps.get_db_session_factory", lambda: factory)
    monkeypatch.setattr("app.db.engine.get_session_factory", lambda: factory)
    monkeypatch.setattr(
        "app.core.deploy.jobs.run_job_heartbeat_loop", fake_heartbeat
    )
    monkeypatch.setattr("app.core.deploy.jobs.run_stale_job_sweeper", fake_sweeper)
    monkeypatch.setattr(
        "app.core.notifications.container_monitor.run_monitoring_loop", fake_monitor
    )
    monkeypatch.setattr(
        app_module, "run_preview_gc_loop", lambda session_factory: fake_monitor()
    )

    def unavailable_orchestrator() -> ContainerOrchestrator:
        raise ProviderConnectionError("not available")

    monkeypatch.setattr("app.api.deps.get_orchestrator", unavailable_orchestrator)

    monkeypatch.setenv("VELA_E2E", "1")
    monkeypatch.setenv("VELA_BACKGROUND_LOOPS_ENABLED", "0")
    async with app_module._lifespan(app_module.create_app()):
        await asyncio.sleep(0)
        assert calls == ["heartbeat"]
    assert stopped == ["heartbeat"]

    calls.clear()
    stopped.clear()
    monkeypatch.setenv("VELA_BACKGROUND_LOOPS_ENABLED", "1")
    async with app_module._lifespan(app_module.create_app()):
        await asyncio.sleep(0)
        assert calls == ["heartbeat", "sweep"]
    assert sorted(stopped) == ["heartbeat", "sweep"]


async def test_stack_job_service_states_in_order(
    registry: DeployJobRegistry,
) -> None:
    job = await _job(registry, kind="stack", services=["web", "api"])
    assert [(s.name, s.state) for s in job.services] == [
        ("web", "pending"),
        ("api", "pending"),
    ]
    await registry.set_phase(job.job_id, "deploying")
    await registry.set_service_state(job.job_id, "web", "building")
    await registry.set_service_state(job.job_id, "web", "running")
    await registry.set_service_state(job.job_id, "api", "failed")
    await registry.complete_failure(
        job.job_id, {"code": "deploy_failed", "detail": "boom", "failed_service": "api"}
    )
    stored = await registry.get(job.job_id)
    assert stored is not None
    assert stored.status == "failed"
    assert stored.finished_at is not None
    assert stored.phase == "deploying"
    assert [(s.name, s.state) for s in stored.services] == [
        ("web", "running"),
        ("api", "failed"),
    ]
    active = await registry.active(project_ids={PROJECT_ID})
    assert [item.job_id for item in active] == [job.job_id]


async def test_terminal_jobs_hidden_after_ttl_but_retained_for_metrics(
    registry: DeployJobRegistry,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    job = await _job(registry)
    await registry.complete_failure(
        job.job_id, {"code": "deploy_failed", "detail": "boom"}
    )
    async with db_session_factory() as session:
        record = await session.get(DeployJobRecord, job.job_id)
        assert record is not None
        # Older than the poller window but inside the outcome retention window.
        record.finished_at = datetime.now(UTC) - timedelta(
            seconds=TERMINAL_JOB_TTL + 1
        )
        await session.commit()
    assert await registry.active(project_ids={PROJECT_ID}) == []
    # get() still sees the row so the 24h success-rate metric can count it.
    assert await registry.get(job.job_id) is not None


async def test_terminal_jobs_swept_after_retention(
    registry: DeployJobRegistry,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    job = await _job(registry)
    await registry.complete_failure(
        job.job_id, {"code": "deploy_failed", "detail": "boom"}
    )
    async with db_session_factory() as session:
        record = await session.get(DeployJobRecord, job.job_id)
        assert record is not None
        record.finished_at = datetime.now(UTC) - timedelta(
            hours=OUTCOME_RETENTION_HOURS + 1
        )
        await session.commit()
    assert await registry.active(project_ids={PROJECT_ID}) == []
    assert await registry.get(job.job_id) is None


async def test_terminal_transition_is_idempotent(
    registry: DeployJobRegistry,
) -> None:
    job = await _job(registry)
    await registry.complete_failure(
        job.job_id, {"code": "deploy_failed", "detail": "first"}
    )
    await registry.complete_failure(
        job.job_id, {"code": "deploy_failed", "detail": "second"}
    )
    await registry.complete_success(job.job_id, {"ok": True})
    stored = await registry.get(job.job_id)
    assert stored is not None
    assert stored.status == "failed"
    assert stored.error is not None
    assert stored.error["detail"] == "first"
    assert stored.result is None


def test_classify_deploy_error_known_types() -> None:
    override = classify_deploy_error(NeedsBuildOverrideError("detection failed"))
    assert override == {"code": "needs_build_override", "detail": "detection failed"}

    build = classify_deploy_error(
        ImageBuildError("build blew up", build_log="step 1\nfailed")
    )
    assert build["code"] == "build_failed"
    assert build["detail"] == "build blew up"
    assert build["build_log"] == "step 1\nfailed"

    provider = classify_deploy_error(ProviderConnectionError("docker down"))
    assert provider == {"code": "provider_unavailable", "detail": "docker down"}

    domain = classify_deploy_error(ProjectAccessDeniedError("no access"))
    assert domain == {"code": "deploy_failed", "detail": "no access"}

    other = classify_deploy_error(RuntimeError("weird"))
    assert other == {
        "code": "deploy_failed",
        "detail": "Deploy failed due to an unexpected error.",
    }


async def test_spawn_runs_coroutine_and_cancel_all_stops_workers(
    registry: DeployJobRegistry,
) -> None:
    job = await _job(registry)
    started = asyncio.Event()

    async def worker() -> None:
        started.set()
        await asyncio.sleep(5)

    registry.spawn(job.job_id, worker())
    await asyncio.wait_for(started.wait(), timeout=1)
    await registry.cancel_all()


async def _create_job(
    registry: DeployJobRegistry, seeded_user: User, **overrides: Any
) -> DeployJob:
    project_id = seeded_user.personal_project_id
    assert project_id is not None
    params: dict[str, Any] = {
        "kind": "container",
        "project_id": project_id,
        "user_id": seeded_user.id,
        "name": "web",
        "source_label": "nginx:alpine",
    }
    params.update(overrides)
    return await registry.create(**params)


def test_active_deploys_requires_auth(anonymous_client: TestClient) -> None:
    assert anonymous_client.get("/api/deploys/active").status_code == 401


async def test_active_deploys_lists_in_progress_job(
    api_client: TestClient, seeded_user: User, deploy_jobs: DeployJobRegistry
) -> None:
    job = await _create_job(deploy_jobs, seeded_user)
    listed = api_client.get("/api/deploys/active")
    assert listed.status_code == 200
    jobs = listed.json()
    assert [entry["job_id"] for entry in jobs] == [job.job_id]
    assert jobs[0]["kind"] == "container"
    assert jobs[0]["status"] == "in_progress"
    assert jobs[0]["phase"] == "queued"
    assert jobs[0]["name"] == "web"
    assert jobs[0]["source_label"] == "nginx:alpine"
    assert jobs[0]["services"] == []
    assert jobs[0]["error"] is None
    assert jobs[0]["result"] is None
    assert jobs[0]["finished_at"] is None


async def test_active_deploys_keeps_terminal_job_visible(
    api_client: TestClient, seeded_user: User, deploy_jobs: DeployJobRegistry
) -> None:
    job = await _create_job(deploy_jobs, seeded_user)
    await deploy_jobs.complete_failure(
        job.job_id, {"code": "deploy_failed", "detail": "boom"}
    )
    jobs = api_client.get("/api/deploys/active").json()
    assert [entry["job_id"] for entry in jobs] == [job.job_id]
    assert jobs[0]["status"] == "failed"
    assert jobs[0]["error"] == {"code": "deploy_failed", "detail": "boom"}


async def test_active_deploys_scoped_to_caller_projects(
    api_client: TestClient,
    other_user_client: TestClient,
    seeded_user: User,
    deploy_jobs: DeployJobRegistry,
) -> None:
    job = await _create_job(deploy_jobs, seeded_user)
    mine = {
        entry["job_id"] for entry in api_client.get("/api/deploys/active").json()
    }
    assert job.job_id in mine
    theirs = {
        entry["job_id"]
        for entry in other_user_client.get("/api/deploys/active").json()
    }
    assert job.job_id not in theirs


def test_active_deploys_unknown_project_404(api_client: TestClient) -> None:
    response = api_client.get(f"/api/deploys/active?project_id={uuid.uuid4()}")
    assert response.status_code == 404


async def test_active_deploys_echoes_stack_services(
    api_client: TestClient, seeded_user: User, deploy_jobs: DeployJobRegistry
) -> None:
    job = await _create_job(
        deploy_jobs, seeded_user, kind="stack", name="my-stack", services=["web", "api"]
    )
    jobs = api_client.get("/api/deploys/active").json()
    assert jobs[0]["kind"] == "stack"
    assert jobs[0]["services"] == [
        {"name": "web", "state": "pending"},
        {"name": "api", "state": "pending"},
    ]
    _ = job


def _create_template(api_client: TestClient) -> str:
    response = api_client.post(
        "/api/dockerfiles/",
        json={"name": f"tpl-{uuid.uuid4().hex[:8]}", "contents": "FROM nginx:alpine\n"},
    )
    assert response.status_code == 201
    return response.json()["id"]


def _submit_run(api_client: TestClient, json_body: dict[str, Any]):
    return api_client.post("/api/containers/run", json=json_body)


def wait_for_deploy(
    client: TestClient, job_id: str, timeout: float = 10.0
) -> dict[str, Any]:
    """Poll /api/deploys/active until the job reaches a terminal state."""
    deadline = time.monotonic() + timeout
    last: dict[str, Any] | None = None
    # Outlast the detached worker so no poll's request-session teardown
    # ROLLBACK overlaps the worker's transaction on the shared in-memory
    # SQLite connection (the worker already finished when polling starts).
    time.sleep(0.2)
    while True:
        jobs = client.get("/api/deploys/active").json()
        last = next(
            (entry for entry in jobs if entry["job_id"] == job_id), None
        )
        if last is not None and last["status"] != "in_progress":
            return last
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"deploy job {job_id} did not finish in {timeout}s; last={last}"
            )
        time.sleep(0.1)


def test_post_deploy_phase_failure_does_not_fail_job(
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_set_phase = DeployJobRegistry.set_phase

    async def flaky_set_phase(
        self: DeployJobRegistry,
        job_id: str,
        phase: str,
        phase_detail: str | None = None,
    ) -> None:
        if phase == "routing":
            raise RuntimeError("registry write failed")
        await original_set_phase(self, job_id, phase, phase_detail)

    monkeypatch.setattr(DeployJobRegistry, "set_phase", flaky_set_phase)
    accepted = api_client.post(
        "/api/containers/run",
        json={"source_kind": "image", "image_ref": "nginx:alpine"},
    )
    assert accepted.status_code == 202, accepted.text
    job = wait_for_deploy(api_client, accepted.json()["job_id"])
    assert job["status"] == "succeeded", job


def test_run_returns_202_and_job_completes_with_run_response_shape(
    api_client: TestClient,
    fake_orchestrator: FakeContainerOrchestrator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VELA_PUBLIC_ROUTE_DOMAIN", "apps.example.com")
    accepted = _submit_run(
        api_client,
        {
            "source_kind": "image",
            "image_ref": "nginx:alpine",
            "public_route": True,
            "container_port": 80,
            "env_vars": {"FOO": "bar"},
        },
    )
    assert accepted.status_code == 202
    body = accepted.json()
    assert body["status"] == "in_progress"

    job = wait_for_deploy(api_client, body["job_id"])
    assert job["phase"] in {"starting", "routing"}
    assert job["status"] == "succeeded"
    result = job["result"]
    assert result["kind"] == "image"
    assert result["image"] == "nginx:alpine"
    assert result["route_wired"] is True
    assert result["public_url"].startswith("https://")
    assert result["container"]["status"] == "running"
    assert fake_orchestrator.last_deploy_config is not None


def test_run_job_persists_deployment_record(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VELA_PUBLIC_ROUTE_DOMAIN", "apps.example.com")
    accepted = _submit_run(
        api_client,
        {"source_kind": "image", "image_ref": "nginx:alpine", "env_vars": {"FOO": "bar"}},
    )
    job = wait_for_deploy(api_client, accepted.json()["job_id"])
    assert job["status"] == "succeeded"

    listed = api_client.get("/api/deployments/")
    rows = listed.json()
    assert rows[0]["env_vars"] == {"FOO": "<REDACTED>"}


def test_run_job_error_contract_build_failure(
    api_client: TestClient,
    fake_orchestrator: FakeContainerOrchestrator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failing_build(self, dockerfile_contents: str, *, tag: str):
        _ = self, dockerfile_contents, tag
        raise ImageBuildError("boom during build", build_log="step 1\nfailed")

    monkeypatch.setattr(
        "app.core.build.default_image_builder.DefaultImageBuilder.build_from_dockerfile_template",
        failing_build,
    )
    accepted = _submit_run(
        api_client,
        {
            "source_kind": "dockerfile_template",
            "dockerfile_template_id": _create_template(api_client),
        },
    )
    job = wait_for_deploy(api_client, accepted.json()["job_id"])
    assert job["status"] == "failed"
    assert job["error"]["code"] == "build_failed"
    assert job["error"]["detail"] == "boom during build"
    assert "failed" in job["error"]["build_log"]


def test_run_job_error_contract_needs_build_override(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def empty_clone(
        *, url: str, branch: str, dest: Path, access_token: str | None = None
    ) -> None:
        _ = url, branch, access_token
        dest.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(
        "app.core.build.default_image_builder.git_shallow_clone", empty_clone
    )
    accepted = _submit_run(
        api_client,
        {"source": "https://github.com/example/empty.git", "git_branch": "main"},
    )
    job = wait_for_deploy(api_client, accepted.json()["job_id"])
    assert job["status"] == "failed"
    assert job["error"]["code"] == "needs_build_override"
    assert "detail" in job["error"]


def test_run_sync_400_stays_sync_for_missing_public_route_domain(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VELA_PUBLIC_ROUTE_DOMAIN", raising=False)
    response = _submit_run(
        api_client, {"source": "nginx:alpine", "public_route": True}
    )
    assert response.status_code == 400
    assert "VELA_PUBLIC_ROUTE_DOMAIN" in response.json()["detail"]


def test_run_sync_422_stays_sync_for_bad_payload(api_client: TestClient) -> None:
    assert (
        _submit_run(
            api_client,
            {
                "source_kind": "image",
                "image_ref": "nginx:alpine",
                "command": [],
            },
        ).status_code
        == 422
    )


def _create_stack(api_client: TestClient, name: str, services: list[dict[str, Any]]) -> str:
    created = api_client.post(
        "/api/stacks/", json={"name": name, "services": services}
    )
    assert created.status_code == 201
    return created.json()["id"]


def _image_service(name: str, ref: str, **extra: Any) -> dict[str, Any]:
    service = {
        "service_name": name,
        "source_kind": "image",
        "source_ref": ref,
        "container_port": 80,
        "env_vars": {},
        "public_route": False,
    }
    service.update(extra)
    return service


def test_stack_deploy_returns_202_and_completes(
    api_client: TestClient, fake_orchestrator: FakeContainerOrchestrator
) -> None:
    stack_id = _create_stack(
        api_client, "jobs-stack", [_image_service("web", "nginx:alpine")]
    )
    network_name = api_client.get(f"/api/stacks/{stack_id}").json()["network_name"]

    accepted = api_client.post(f"/api/stacks/{stack_id}/deploy")
    assert accepted.status_code == 202
    job = wait_for_deploy(api_client, accepted.json()["job_id"])
    assert job["kind"] == "stack"
    assert job["status"] == "succeeded"
    assert job["services"] == [{"name": "web", "state": "running"}]
    assert job["result"] == {
        "containers": [
            {
                "service_name": "web",
                "container_id": job["result"]["containers"][0]["container_id"],
                "container_name": job["result"]["containers"][0]["container_name"],
            }
        ]
    }
    assert network_name in fake_orchestrator._networks

    api_client.delete(f"/api/stacks/{stack_id}")


def test_stack_deploy_persist_survives_teardown_rollback(
    api_client: TestClient,
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Force the shared-connection hazard deterministically: the first
    # commit that stages DeploymentRecords gets a competing ROLLBACK on
    # the shared in-memory connection between its flush and COMMIT — the
    # same interleaving a poll request's session teardown can cause.
    raced = False
    original_commit = AsyncSession.commit

    async def racy_commit(self: AsyncSession) -> None:
        nonlocal raced
        if not raced and any(
            isinstance(obj, DeploymentRecord) for obj in self.sync_session.new
        ):
            raced = True
            await self.flush()
            async with db_session_factory() as competitor:
                await competitor.execute(select(1))
                await competitor.rollback()
        await original_commit(self)

    monkeypatch.setattr(AsyncSession, "commit", racy_commit)

    stack_id = _create_stack(
        api_client,
        "jobs-persist-stack",
        [
            _image_service("web", "nginx:alpine"),
            _image_service("api", "python:3.12-slim", depends_on=["web"]),
        ],
    )
    accepted = api_client.post(f"/api/stacks/{stack_id}/deploy")
    assert accepted.status_code == 202
    job = wait_for_deploy(api_client, accepted.json()["job_id"])
    assert job["status"] == "succeeded"

    listed = api_client.get("/api/deployments/")
    persisted_ids = {row["container_id"] for row in listed.json()}
    for container in job["result"]["containers"]:
        assert container["container_id"] in persisted_ids
    api_client.delete(f"/api/stacks/{stack_id}")


def test_stack_deploy_persist_commit_failure_never_fails_job(
    api_client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The commit staging DeploymentRecords can fail mid-flush (e.g. an
    # IntegrityError from a concurrent writer on the shared test
    # connection). The persist retry must absorb it, retry, and never
    # fail the deploy job or leak raw SQLAlchemy text onto the job. The
    # failure is injected into the sync Session.flush that the real
    # Session.commit runs internally, after the flush has actually run, so
    # the commit machinery performs its internal rollback and detaches the
    # flushed records from the identity map — the state a real failed
    # commit leaves behind.
    from sqlalchemy.orm import Session

    raised = False
    original_flush = Session.flush

    def failing_flush(self: Session, *args: Any, **kwargs: Any) -> None:
        nonlocal raised
        if not raised and any(
            isinstance(obj, DeploymentRecord) for obj in self.new
        ):
            raised = True
            original_flush(self)
            raise IntegrityError(
                "INSERT INTO deployment_records (id) VALUES (?)",
                {"id": "persist-test"},
                Exception("UNIQUE constraint failed: deployment_records.id"),
            )
        original_flush(self, *args, **kwargs)

    monkeypatch.setattr(Session, "flush", failing_flush)

    stack_id = _create_stack(
        api_client,
        "jobs-persist-fail-stack",
        [
            _image_service("web", "nginx:alpine"),
            _image_service("api", "python:3.12-slim", depends_on=["web"]),
        ],
    )
    accepted = api_client.post(f"/api/stacks/{stack_id}/deploy")
    assert accepted.status_code == 202
    job = wait_for_deploy(api_client, accepted.json()["job_id"])
    assert job["status"] == "succeeded"
    error_text = str(job.get("error") or "")
    assert "IntegrityError" not in error_text
    assert "sqlalchemy" not in error_text.lower()

    listed = api_client.get("/api/deployments/")
    persisted_ids = {row["container_id"] for row in listed.json()}
    for container in job["result"]["containers"]:
        assert container["container_id"] in persisted_ids
    api_client.delete(f"/api/stacks/{stack_id}")


def test_stack_deploy_scaling_policy_persist_lands_one_record_per_container(
    api_client: TestClient,
    db_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # upsert_policy commits the worker's shared session while the
    # service's DeploymentRecord is already staged, so the row lands via
    # that intermediate commit. The terminal persist must treat rows
    # landed by intermediate commits as complete (idempotent staging) and
    # insert no duplicates.
    stack_id = _create_stack(
        api_client,
        "jobs-policy-stack",
        [
            _image_service("web", "nginx:alpine"),
            _image_service(
                "api",
                "python:3.12-slim",
                depends_on=["web"],
                scaling_policy={},
            ),
        ],
    )
    accepted = api_client.post(f"/api/stacks/{stack_id}/deploy")
    assert accepted.status_code == 202
    job = wait_for_deploy(api_client, accepted.json()["job_id"])
    assert job["status"] == "succeeded"

    container_ids = [
        container["container_id"] for container in job["result"]["containers"]
    ]

    async def count_rows() -> dict[str, int]:
        async with db_session_factory() as session:
            rows = await session.execute(
                select(DeploymentRecord.container_id).where(
                    DeploymentRecord.container_id.in_(container_ids)
                )
            )
            counts: dict[str, int] = {}
            for container_id in rows.scalars():
                counts[container_id] = counts.get(container_id, 0) + 1
            return counts

    counts = asyncio.run(count_rows())
    assert set(counts) == set(container_ids)
    assert all(count == 1 for count in counts.values())
    api_client.delete(f"/api/stacks/{stack_id}")


def test_stack_deploy_partial_failure_reports_failed_service(
    api_client: TestClient, fake_orchestrator: FakeContainerOrchestrator
) -> None:
    fake_orchestrator.fail_deploy_for_image("python:3.12-slim")
    stack_id = _create_stack(
        api_client,
        "jobs-rollback-stack",
        [
            _image_service("web", "nginx:alpine"),
            _image_service("api", "python:3.12-slim", depends_on=["web"]),
        ],
    )
    network_name = api_client.get(f"/api/stacks/{stack_id}").json()["network_name"]

    accepted = api_client.post(f"/api/stacks/{stack_id}/deploy")
    assert accepted.status_code == 202
    job = wait_for_deploy(api_client, accepted.json()["job_id"])

    assert job["status"] == "failed"
    assert job["error"]["code"] == "deploy_failed"
    assert job["error"]["failed_service"] == "api"
    assert "api" in job["error"]["detail"]
    states = {service["name"]: service["state"] for service in job["services"]}
    assert states == {"web": "running", "api": "failed"}

    assert network_name not in fake_orchestrator._networks
    api_client.delete(f"/api/stacks/{stack_id}")


def test_stack_deploy_needs_build_override_job_error(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def empty_clone(
        *, url: str, branch: str, dest: Path, access_token: str | None = None
    ) -> None:
        _ = url, branch, access_token
        dest.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(
        "app.core.build.default_image_builder.git_shallow_clone", empty_clone
    )
    stack_id = _create_stack(
        api_client,
        "jobs-override-stack",
        [
            {
                "service_name": "api",
                "source_kind": "git",
                "source_ref": "https://github.com/example/empty.git",
                "git_branch": "main",
                "container_port": 80,
                "env_vars": {},
                "public_route": False,
            }
        ],
    )
    accepted = api_client.post(f"/api/stacks/{stack_id}/deploy")
    assert accepted.status_code == 202
    job = wait_for_deploy(api_client, accepted.json()["job_id"])
    assert job["status"] == "failed"
    assert job["error"]["code"] == "needs_build_override"
    assert "api" in job["error"]["detail"]
    api_client.delete(f"/api/stacks/{stack_id}")


def test_stack_deploy_viewer_still_404_sync(
    api_client: TestClient, seeded_user: User
) -> None:
    # ownership check happens before the job exists (covered fully in
    # test_stack_permissions.py); here only the sync 404 path matters.
    assert api_client.post(f"/api/stacks/{uuid.uuid4()}/deploy").status_code == 404
