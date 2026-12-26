from __future__ import annotations

import asyncio
import json
import multiprocessing
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.traffic import database_traffic_router as database_router_module
from app.core.traffic.database_traffic_router import DatabaseTrafficRouter
from app.core.traffic.file_lock import InterProcessFileLock
from app.core.traffic.traffic_models import BackendServer, RouteSpec
from app.db.base import Base


@pytest.fixture
def router(tmp_path, db_session_factory):
    return DatabaseTrafficRouter(
        session_factory=db_session_factory,
        traefik_dynamic_file=tmp_path / "traefik-http.yml",
    )


def _spec(host: str) -> RouteSpec:
    return RouteSpec(
        route_id=uuid4().hex,
        host=host,
        path_prefix="/",
        backend_servers=[BackendServer(host="web", port=80)],
        tls_enabled=False,
        entrypoints=["web"],
    )


def _named_spec(route_id: str) -> RouteSpec:
    return RouteSpec(
        route_id=route_id,
        host=f"{route_id}.example",
        path_prefix="/",
        backend_servers=[BackendServer(host="web", port=80)],
        tls_enabled=False,
        entrypoints=["web"],
    )


def _published_hosts(path: Path) -> set[str]:
    document = json.loads(path.read_text(encoding="utf-8"))
    routers = document.get("http", {}).get("routers", {})
    return {
        config["rule"].removeprefix("Host(`").removesuffix("`)")
        for config in routers.values()
    }


def _run_route_ops_in_child(
    db_path: str, output_path: str, ops: list[tuple[str, str]], started
) -> None:
    async def run() -> None:
        from sqlalchemy.ext.asyncio import (
            AsyncSession,
            async_sessionmaker,
            create_async_engine,
        )

        from app.core.traffic.database_traffic_router import DatabaseTrafficRouter
        from app.core.traffic.traffic_models import BackendServer, RouteSpec

        engine = create_async_engine(
            f"sqlite+aiosqlite:///{db_path}", connect_args={"timeout": 30}
        )
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        router = DatabaseTrafficRouter(
            session_factory=factory, traefik_dynamic_file=Path(output_path)
        )
        started.set()
        try:
            for kind, route_id in ops:
                spec = RouteSpec(
                    route_id=route_id,
                    host=f"{route_id}.example",
                    path_prefix="/",
                    backend_servers=[BackendServer(host="web", port=80)],
                    tls_enabled=False,
                    entrypoints=["web"],
                )
                if kind == "upsert":
                    await router.upsert_route(spec)
                else:
                    await router.remove_route(route_id)
        finally:
            await engine.dispose()

    asyncio.run(run())


async def _file_router(tmp_path: Path) -> tuple[AsyncEngine, DatabaseTrafficRouter]:
    db_path = tmp_path / "traffic.sqlite3"
    output_path = tmp_path / "traefik-http.yml"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}", connect_args={"timeout": 30}
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, DatabaseTrafficRouter(
        session_factory=factory, traefik_dynamic_file=output_path
    )


def _run_blocked_child(
    tmp_path: Path,
    router: DatabaseTrafficRouter,
    ops: list[tuple[str, str]],
) -> None:
    db_path = tmp_path / "traffic.sqlite3"
    lock_path = router.traefik_dynamic_file.with_name(
        router.traefik_dynamic_file.name + ".lock"
    )
    context = multiprocessing.get_context("spawn")
    started = context.Event()
    process = context.Process(
        target=_run_route_ops_in_child,
        args=(str(db_path), str(router.traefik_dynamic_file), ops, started),
    )
    try:
        with InterProcessFileLock(lock_path):
            process.start()
            assert started.wait(timeout=15)
            time.sleep(0.5)
            assert process.is_alive()
        process.join(timeout=30)
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.terminate()
        if process.pid is not None:
            process.join(timeout=5)


@pytest.mark.asyncio
async def test_upsert_get_remove_round_trip(router) -> None:
    spec = _spec("web.example")
    info = await router.upsert_route(spec)
    assert info.route_id == spec.route_id
    assert (await router.get_route(spec.route_id)).host == "web.example"
    assert len(await router.list_routes()) == 1
    await router.remove_route(spec.route_id)
    assert await router.list_routes() == []


@pytest.mark.asyncio
async def test_upsert_regenerates_traefik_document(router) -> None:
    spec = _spec("web.example")
    await router.upsert_route(spec)
    content = router.traefik_dynamic_file.read_text(encoding="utf-8")
    assert "web.example" in content


@pytest.mark.asyncio
async def test_cross_process_lock_blocks_second_writer_until_release(
    tmp_path: Path,
) -> None:
    engine, router = await _file_router(tmp_path)
    try:
        await router.upsert_route(_named_spec("existing"))
        _run_blocked_child(tmp_path, router, [("upsert", "child-route")])
        assert _published_hosts(router.traefik_dynamic_file) == {
            "existing.example",
            "child-route.example",
        }
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cross_process_lock_blocks_removal_until_release(
    tmp_path: Path,
) -> None:
    engine, router = await _file_router(tmp_path)
    try:
        await router.upsert_route(_named_spec("keep"))
        await router.upsert_route(_named_spec("removed"))
        _run_blocked_child(tmp_path, router, [("delete", "removed")])
        assert _published_hosts(router.traefik_dynamic_file) == {"keep.example"}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cancelled_upsert_waits_for_publication_before_releasing_lock(
    router, db_session_factory, monkeypatch
) -> None:
    original_write = database_router_module._atomic_write_bytes
    write_started = threading.Event()
    release_write = threading.Event()
    first_write = True

    def delayed_write(target: Path, data: bytes) -> None:
        nonlocal first_write
        if first_write:
            first_write = False
            write_started.set()
            assert release_write.wait(timeout=10)
        original_write(target, data)

    monkeypatch.setattr(database_router_module, "_atomic_write_bytes", delayed_write)
    first_spec = _spec("first.example")
    task = asyncio.create_task(router.upsert_route(first_spec))
    assert await asyncio.to_thread(write_started.wait, 10)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done()
    release_write.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    second_router = DatabaseTrafficRouter(
        session_factory=db_session_factory,
        traefik_dynamic_file=router.traefik_dynamic_file,
    )
    second_spec = _spec("second.example")
    await asyncio.wait_for(second_router.upsert_route(second_spec), timeout=5)
    assert _published_hosts(router.traefik_dynamic_file) == {
        "first.example",
        "second.example",
    }


@pytest.mark.asyncio
async def test_cancelled_acquire_releases_lock_after_acquire_finishes(
    router, db_session_factory, monkeypatch
) -> None:
    acquire_started = threading.Event()
    allow_acquire = threading.Event()
    original_acquire = router._publish_lock.acquire

    def delayed_acquire() -> None:
        acquire_started.set()
        assert allow_acquire.wait(timeout=10)
        original_acquire()

    monkeypatch.setattr(router._publish_lock, "acquire", delayed_acquire)
    task = asyncio.create_task(router.upsert_route(_spec("cancelled.example")))
    assert await asyncio.to_thread(acquire_started.wait, 10)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done()
    allow_acquire.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    second_router = DatabaseTrafficRouter(
        session_factory=db_session_factory,
        traefik_dynamic_file=router.traefik_dynamic_file,
    )
    second_spec = _spec("second.example")
    await asyncio.wait_for(second_router.upsert_route(second_spec), timeout=5)
    assert _published_hosts(router.traefik_dynamic_file) == {"second.example"}


@pytest.mark.asyncio
async def test_publication_error_releases_lock(
    router, db_session_factory, monkeypatch
) -> None:
    def failing_write(target: Path, data: bytes) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(
            database_router_module, "_atomic_write_bytes", failing_write
        )
        with pytest.raises(OSError, match="disk full"):
            await router.upsert_route(_spec("failed.example"))

    second_router = DatabaseTrafficRouter(
        session_factory=db_session_factory,
        traefik_dynamic_file=router.traefik_dynamic_file,
    )
    second_spec = _spec("after-failure.example")
    await asyncio.wait_for(second_router.upsert_route(second_spec), timeout=5)
    assert _published_hosts(router.traefik_dynamic_file) == {
        "failed.example",
        "after-failure.example",
    }
