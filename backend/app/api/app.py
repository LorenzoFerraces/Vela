"""FastAPI application factory."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.datastructures import MutableHeaders
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import bootstrap_env  # loads backend/.env before other app imports.
from app.api.deps import validate_traffic_router_config
from app.api.errors import register_exception_handlers
from app.api.routes import (
    admin,
    audit,
    auth,
    builder,
    containers,
    deployments,
    deploys,
    dockerfile_templates,
    github,
    images,
    logs,
    metrics,
    projects,
    prometheus,
    scaling,
    secrets,
    settings,
    stacks,
    tokens,
    traffic,
    users,
    webhooks,
)
from app.core.deploy.jobs import DeployJobRegistry
from app.core.previews import collect_expired_previews

API_PREFIX = "/api"
logger = logging.getLogger(__name__)


async def run_preview_gc_loop(session_factory) -> None:
    """Sweep expired PR previews once a minute."""
    from app.api.deps import get_orchestrator, get_traffic_router

    while True:
        try:
            async with session_factory() as session:
                await collect_expired_previews(
                    session, get_orchestrator(), get_traffic_router(),
                )
        except Exception:
            logger.exception("Preview GC cycle failed")
        await asyncio.sleep(60)


@asynccontextmanager
async def _lifespan(_application: FastAPI):
    from app.api.deps import (
        get_db_session_factory,
        get_orchestrator,
        get_traffic_router,
    )
    from app.core.auth.bootstrap import ensure_admin_user
    from app.core.deploy.jobs import run_job_heartbeat_loop, run_stale_job_sweeper
    from app.core.exceptions import ProviderConnectionError, TrafficRouterError
    from app.core.logging.collector import COLLECTOR_ENABLED, LogCollector
    from app.core.monitoring.metrics_collector import run_metrics_collector
    from app.core.notifications.container_monitor import run_monitoring_loop
    from app.core.scaling.scaling_engine import run_scaling_loop
    from app.db.engine import get_session_factory
    from app.e2e_support import ensure_e2e_database

    await ensure_e2e_database()
    try:
        async with get_session_factory()() as session:
            await ensure_admin_user(session)
    except ValueError as exc:
        logger.error("Bootstrap admin configuration is invalid: %s", exc)
        raise

    deploy_jobs = DeployJobRegistry(get_db_session_factory())
    _application.state.deploy_jobs = deploy_jobs

    heartbeat_task: asyncio.Task[None] = asyncio.create_task(
        run_job_heartbeat_loop(deploy_jobs)
    )
    stale_sweep_task: asyncio.Task[None] | None = None
    monitor_task: asyncio.Task[None] | None = None
    metrics_task: asyncio.Task[None] | None = None
    scaling_task: asyncio.Task[None] | None = None
    preview_gc_task: asyncio.Task[None] | None = None
    log_collector: LogCollector | None = None

    try:
        if os.getenv("VELA_BACKGROUND_LOOPS_ENABLED", "1") == "1":
            stale_sweep_task = asyncio.create_task(
                run_stale_job_sweeper(get_db_session_factory())
            )
            monitor_task = asyncio.create_task(run_monitoring_loop())
            preview_gc_task = asyncio.create_task(
                run_preview_gc_loop(get_db_session_factory())
            )
            try:
                orchestrator = get_orchestrator()
            except ProviderConnectionError as exc:
                logger.warning(
                    "Container provider unavailable at startup (%s); metrics and scaling loops will not run.",
                    exc,
                )
            else:
                metrics_task = asyncio.create_task(run_metrics_collector(orchestrator))
                try:
                    traffic_router = get_traffic_router()
                except (ProviderConnectionError, TrafficRouterError) as exc:
                    logger.warning(
                        "Traffic router unavailable at startup (%s); scaling loop will not run.",
                        exc,
                    )
                else:
                    scaling_task = asyncio.create_task(
                        run_scaling_loop(orchestrator, traffic_router)
                    )

            if COLLECTOR_ENABLED:
                try:
                    log_orchestrator = get_orchestrator()
                except ProviderConnectionError as exc:
                    logger.warning(
                        "Log collector unavailable at startup (%s); log collection will not run.",
                        exc,
                    )
                else:
                    log_collector = LogCollector(log_orchestrator)
                    await log_collector.start()

        yield
    finally:
        await deploy_jobs.cancel_all()
        tasks = (
            heartbeat_task,
            stale_sweep_task,
            monitor_task,
            metrics_task,
            scaling_task,
            preview_gc_task,
        )
        for task in tasks:
            if task is not None:
                task.cancel()
        if log_collector is not None:
            await log_collector.stop()
        for task in tasks:
            if task is not None:
                with suppress(asyncio.CancelledError):
                    await task


class SecurityHeadersMiddleware:
    """Pure ASGI response-start wrapper adding baseline security headers (SOC2 CC6.6/CC6.7).

    Registered as the outermost user middleware so it also sees responses
    generated by inner middlewares, including CORS preflight replies and
    error responses produced by the exception handlers. Unhandled crash
    responses emitted by Starlette's ServerErrorMiddleware sit above any
    user middleware and cannot receive these headers.
    """

    _HEADERS = (
        ("x-content-type-options", "nosniff"),
        ("x-frame-options", "DENY"),
        ("referrer-policy", "strict-origin-when-cross-origin"),
        ("permissions-policy", "geolocation=(), microphone=(), camera=()"),
    )

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # HSTS only when served over HTTPS (infra terminates TLS); harmless otherwise.
        https = scope.get("scheme") == "https"

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(raw=message["headers"])
                for name, value in self._HEADERS:
                    headers.setdefault(name, value)
                if https:
                    headers.setdefault(
                        "strict-transport-security",
                        "max-age=31536000; includeSubDomains",
                    )
            await send(message)

        await self.app(scope, receive, send_with_headers)


def create_app() -> FastAPI:
    """
    Create and configure the FastAPI application used by the service.

    The returned application is configured with a custom startup/shutdown lifespan, CORS middleware, global exception handlers, mounted API routers under the `/api` prefix (containers, builder, images, dockerfiles, traffic, auth, github, settings, deployments), and a health endpoint at `/api/health`.

    Returns:
        FastAPI: A configured FastAPI application instance.
    """
    if os.environ.get("VELA_E2E", "").strip() != "1":
        bootstrap_env.require_deployment_secrets()

    validate_traffic_router_config()

    application = FastAPI(
        title="Vela API",
        description="Container deployment platform — orchestrate, build, and manage containers.",
        version="0.1.0",
        lifespan=_lifespan,
    )

    application.add_middleware(GZipMiddleware)

    application.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:5174",
            "http://127.0.0.1:5174",
            "http://app.example.com:5173",
            "https://app.example.com:5173",
        ],
        allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Outermost user middleware: added after CORS/GZip so it wraps them and
    # sees their responses (preflight replies included).
    application.add_middleware(SecurityHeadersMiddleware)

    register_exception_handlers(application)

    application.include_router(
        containers.router,
        prefix=f"{API_PREFIX}/containers",
        tags=["containers"],
    )
    application.include_router(
        builder.router,
        prefix=f"{API_PREFIX}/builder",
        tags=["builder"],
    )
    application.include_router(
        images.router,
        prefix=f"{API_PREFIX}/images",
        tags=["images"],
    )
    application.include_router(
        dockerfile_templates.router,
        prefix=f"{API_PREFIX}/dockerfiles",
        tags=["dockerfiles"],
    )
    application.include_router(
        traffic.router,
        prefix=API_PREFIX,
        tags=["traffic"],
    )
    application.include_router(
        auth.router,
        prefix=f"{API_PREFIX}/auth",
        tags=["auth"],
    )
    application.include_router(
        tokens.router,
        prefix=f"{API_PREFIX}/tokens",
        tags=["tokens"],
    )
    application.include_router(
        admin.router,
        prefix=f"{API_PREFIX}/admin",
        tags=["admin"],
    )
    application.include_router(
        users.router,
        prefix=f"{API_PREFIX}/users",
        tags=["users"],
    )
    application.include_router(
        github.router_auth,
        prefix=f"{API_PREFIX}/auth",
        tags=["github"],
    )
    application.include_router(
        github.router_resource,
        prefix=f"{API_PREFIX}/github",
        tags=["github"],
    )
    application.include_router(
        settings.router,
        prefix=f"{API_PREFIX}/settings",
        tags=["settings"],
    )
    application.include_router(
        settings.public_router,
        prefix=API_PREFIX,
        tags=["settings"],
    )
    application.include_router(
        deployments.router,
        prefix=f"{API_PREFIX}/deployments",
        tags=["deployments"],
    )
    application.include_router(
        projects.router,
        prefix=f"{API_PREFIX}/projects",
        tags=["projects"],
    )
    application.include_router(
        scaling.router,
        prefix=f"{API_PREFIX}/scaling",
        tags=["scaling"],
    )
    application.include_router(
        logs.router,
        prefix=f"{API_PREFIX}/logs",
        tags=["logs"],
    )
    application.include_router(
        audit.router,
        prefix=f"{API_PREFIX}/audit",
        tags=["audit"],
    )
    application.include_router(
        stacks.router,
        prefix=f"{API_PREFIX}/stacks",
        tags=["stacks"],
    )
    application.include_router(
        deploys.router,
        prefix=f"{API_PREFIX}/deploys",
        tags=["deploys"],
    )
    application.include_router(
        metrics.router,
        prefix=f"{API_PREFIX}/metrics",
        tags=["metrics"],
    )
    application.include_router(
        secrets.router,
        prefix=f"{API_PREFIX}/secrets",
        tags=["secrets"],
    )

    application.include_router(prometheus.router, tags=["prometheus"])
    # Receiver is outside /api: HMAC is its only auth, so it must not appear in
    # the anonymous /api auth regression scan. Config routes carry explicit /api.
    application.include_router(webhooks.router, tags=["webhooks"])

    @application.get(f"{API_PREFIX}/health", tags=["health"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return application


app = create_app()
