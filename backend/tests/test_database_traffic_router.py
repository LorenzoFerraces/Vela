from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import multiprocessing
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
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


def _hold_os_lock(path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def _lock_path(router: DatabaseTrafficRouter) -> Path:
    return router.traefik_dynamic_file.with_name(
        router.traefik_dynamic_file.name + ".lock"
    )


async def _run_blocked_child(
    tmp_path: Path,
    router: DatabaseTrafficRouter,
    ops: list[tuple[str, str]],
) -> None:
    db_path = tmp_path / "traffic.sqlite3"
    context = multiprocessing.get_context("spawn")
    started = context.Event()
    process = context.Process(
        target=_run_route_ops_in_child,
        args=(str(db_path), str(router.traefik_dynamic_file), ops, started),
    )
    try:
        async with InterProcessFileLock(_lock_path(router)):
            process.start()
            assert started.wait(timeout=15)
            await asyncio.sleep(0.5)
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
        await _run_blocked_child(tmp_path, router, [("upsert", "child-route")])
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
        await _run_blocked_child(tmp_path, router, [("delete", "removed")])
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
async def test_cancelled_waiter_exits_before_holder_releases_lock(
    router, db_session_factory
) -> None:
    holder_fd = _hold_os_lock(_lock_path(router))
    task = asyncio.create_task(router.upsert_route(_spec("cancelled.example")))
    try:
        await asyncio.sleep(0.1)
        assert not task.done()
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=1.0)
        assert task in done
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        os.close(holder_fd)
        if not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=5)
        if task.done():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                task.result()

    assert await router.list_routes() == []
    second_router = DatabaseTrafficRouter(
        session_factory=db_session_factory,
        traefik_dynamic_file=router.traefik_dynamic_file,
    )
    second_spec = _spec("second.example")
    await asyncio.wait_for(second_router.upsert_route(second_spec), timeout=5)
    assert _published_hosts(router.traefik_dynamic_file) == {"second.example"}


@pytest.mark.asyncio
async def test_waiting_for_publish_lock_does_not_occupy_thread_pool(
    router,
) -> None:
    loop = asyncio.get_running_loop()
    previous_executor = getattr(loop, "_default_executor", None)
    executor = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(executor)
    holder_fd = _hold_os_lock(_lock_path(router))
    task = asyncio.create_task(router.upsert_route(_spec("waiter.example")))
    try:
        await asyncio.sleep(0.1)
        assert not task.done()
        result = await asyncio.wait_for(
            asyncio.to_thread(lambda: "available"), timeout=1.0
        )
        assert result == "available"
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=1.0)
        assert task in done
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
        os.close(holder_fd)
        if not task.done():
            await asyncio.wait({task}, timeout=5)
        if task.done():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                task.result()
        executor.shutdown(wait=True)
        if previous_executor is not None:
            loop.set_default_executor(previous_executor)
        else:
            loop.set_default_executor(ThreadPoolExecutor(max_workers=1))


@pytest.mark.asyncio
async def test_publish_lock_propagates_non_contention_error(
    router, monkeypatch
) -> None:
    calls = 0
    with monkeypatch.context() as patch:
        if sys.platform == "win32":
            import msvcrt

            original_locking = msvcrt.locking

            def fake_locking(fd: int, mode: int, nbytes: int) -> None:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OSError(errno.EIO, "simulated lock failure")
                original_locking(fd, mode, nbytes)

            patch.setattr(msvcrt, "locking", fake_locking)
        else:
            import fcntl

            original_flock = fcntl.flock

            def fake_flock(fd: int, operation: int) -> None:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OSError(errno.EIO, "simulated lock failure")
                original_flock(fd, operation)

            patch.setattr(fcntl, "flock", fake_flock)

        with pytest.raises(OSError, match="simulated lock failure"):
            await asyncio.wait_for(
                router.upsert_route(_spec("error.example")), timeout=5
            )
    assert calls == 1


@pytest.mark.asyncio
async def test_repeated_cancellation_waits_for_publication_before_releasing_lock(
    router, db_session_factory, monkeypatch
) -> None:
    original_write = database_router_module._atomic_write_bytes
    write_started = threading.Event()
    release_write = threading.Event()
    write_finished = threading.Event()
    first_write = True

    def delayed_write(target: Path, data: bytes) -> None:
        nonlocal first_write
        if first_write:
            first_write = False
            try:
                write_started.set()
                assert release_write.wait(timeout=10)
                original_write(target, data)
            finally:
                write_finished.set()
            return
        original_write(target, data)

    monkeypatch.setattr(database_router_module, "_atomic_write_bytes", delayed_write)
    task = asyncio.create_task(router.upsert_route(_spec("first.example")))
    try:
        assert await asyncio.to_thread(write_started.wait, 10)
        task.cancel()
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()
        release_write.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release_write.set()
        await asyncio.to_thread(write_finished.wait, 10)
        if not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=5)
        if task.done():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                task.result()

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
