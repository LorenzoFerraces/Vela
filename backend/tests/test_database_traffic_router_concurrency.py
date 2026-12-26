from __future__ import annotations

import asyncio
import json
import multiprocessing
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.traffic.database_traffic_router import DatabaseTrafficRouter
from app.core.traffic.traefik_file_traffic_router import _build_traefik_document
from app.core.traffic.traffic_models import BackendServer, RouteSpec
from app.db.base import Base
from app.db.models import TrafficRouteRecord


def _route_spec(route_id: str) -> RouteSpec:
    return RouteSpec(
        route_id=route_id,
        host=f"{route_id}.example",
        path_prefix="/",
        backend_servers=[BackendServer(host="web", port=80)],
        tls_enabled=False,
        entrypoints=["web"],
    )


def _worker(
    db_path: str,
    output_path: str,
    barrier,
    ops: list[tuple[str, str]],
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
        barrier.wait(timeout=30)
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


def _controlled_worker(
    db_path: str,
    output_path: str,
    ops: list[tuple[str, str]],
    ready,
    done,
    write_started=None,
    release_write=None,
) -> None:
    async def run() -> None:
        import app.core.traffic.database_traffic_router as router_module
        from sqlalchemy.ext.asyncio import (
            AsyncSession,
            async_sessionmaker,
            create_async_engine,
        )

        from app.core.traffic.database_traffic_router import DatabaseTrafficRouter
        from app.core.traffic.traffic_models import BackendServer, RouteSpec

        if write_started is not None and release_write is not None:
            original_write = router_module._atomic_write_bytes
            first_write = True

            def delayed_write(target: Path, data: bytes) -> None:
                nonlocal first_write
                if first_write:
                    first_write = False
                    write_started.set()
                    assert release_write.wait(timeout=30)
                original_write(target, data)

            router_module._atomic_write_bytes = delayed_write

        engine = create_async_engine(
            f"sqlite+aiosqlite:///{db_path}", connect_args={"timeout": 30}
        )
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        router = DatabaseTrafficRouter(
            session_factory=factory, traefik_dynamic_file=Path(output_path)
        )
        ready.set()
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
            done.set()

    asyncio.run(run())


async def _create_schema(db_path: Path) -> None:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}", connect_args={"timeout": 30}
    )
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            await connection.run_sync(Base.metadata.create_all)
    finally:
        await engine.dispose()


async def _seed_routes(
    db_path: Path, output_path: Path, route_ids: list[str]
) -> None:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}", connect_args={"timeout": 30}
    )
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            await connection.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        router = DatabaseTrafficRouter(
            session_factory=factory, traefik_dynamic_file=output_path
        )
        for route_id in route_ids:
            await router.upsert_route(_route_spec(route_id))
    finally:
        await engine.dispose()


async def _read_route_hosts(db_path: Path) -> set[str]:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}", connect_args={"timeout": 30}
    )
    try:
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        async with factory() as session:
            rows = (await session.execute(select(TrafficRouteRecord))).scalars().all()
            return {row.host for row in rows}
    finally:
        await engine.dispose()


async def _read_route_specs(
    db_path: Path, output_path: Path
) -> list[RouteSpec]:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}", connect_args={"timeout": 30}
    )
    try:
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        router = DatabaseTrafficRouter(
            session_factory=factory, traefik_dynamic_file=output_path
        )
        return [
            RouteSpec.model_validate(info.model_dump())
            for info in await router.list_routes()
        ]
    finally:
        await engine.dispose()


def _published_hosts(output_path: Path) -> set[str]:
    document = json.loads(output_path.read_text(encoding="utf-8"))
    routers = document.get("http", {}).get("routers", {})
    return {
        config["rule"].removeprefix("Host(`").removesuffix("`)")
        for config in routers.values()
    }


def _run_workers(
    db_path: Path, output_path: Path, ops_per_worker: list[list[tuple[str, str]]]
) -> None:
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(len(ops_per_worker))
    processes = [
        context.Process(
            target=_worker,
            args=(str(db_path), str(output_path), barrier, ops),
        )
        for ops in ops_per_worker
    ]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=60)
        failures = [
            f"worker exitcode={process.exitcode}"
            for process in processes
            if process.exitcode != 0
        ]
        assert not failures, f"workers failed: {failures}"
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
            if process.pid is not None:
                process.join(timeout=5)


async def test_parallel_process_upserts_and_deletes_preserve_every_route(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "traffic.sqlite3"
    output_path = tmp_path / "traefik-http.yml"
    await _seed_routes(db_path, output_path, ["delete-a", "delete-b"])
    surviving_ids = [
        *(f"up-{worker}-{index}" for index in range(5) for worker in range(1, 5))
    ]
    ops_per_worker = [
        [("upsert", f"up-1-{index}") for index in range(5)]
        + [("delete", "delete-a")],
        [("upsert", f"up-2-{index}") for index in range(5)]
        + [("delete", "delete-b")],
        [("upsert", f"up-3-{index}") for index in range(5)],
        [("upsert", f"up-4-{index}") for index in range(5)],
    ]

    _run_workers(db_path, output_path, ops_per_worker)

    expected_hosts = {f"{route_id}.example" for route_id in surviving_ids}
    assert _published_hosts(output_path) == expected_hosts
    assert await _read_route_hosts(db_path) == expected_hosts


async def test_cross_process_delete_and_upsert_publication_match_database(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "traffic.sqlite3"
    output_path = tmp_path / "traefik-http.yml"
    await _seed_routes(db_path, output_path, ["race-old"])

    _run_workers(
        db_path,
        output_path,
        [[("upsert", "race-new")], [("delete", "race-old")]],
    )

    specs = await _read_route_specs(db_path, output_path)
    assert [spec.route_id for spec in specs] == ["race-new"]
    expected_text = json.dumps(
        _build_traefik_document(specs), indent=2, sort_keys=True
    )
    assert output_path.read_text(encoding="utf-8") == expected_text


async def test_stale_publication_is_serialized_between_processes(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "traffic.sqlite3"
    output_path = tmp_path / "traefik-http.yml"
    await _create_schema(db_path)
    context = multiprocessing.get_context("spawn")
    slow_ready = context.Event()
    slow_done = context.Event()
    write_started = context.Event()
    release_write = context.Event()
    fast_ready = context.Event()
    fast_done = context.Event()
    slow = context.Process(
        target=_controlled_worker,
        args=(
            str(db_path),
            str(output_path),
            [("upsert", "slow-a")],
            slow_ready,
            slow_done,
            write_started,
            release_write,
        ),
    )
    fast = context.Process(
        target=_controlled_worker,
        args=(
            str(db_path),
            str(output_path),
            [("upsert", "fast-b")],
            fast_ready,
            fast_done,
        ),
    )
    try:
        slow.start()
        assert slow_ready.wait(timeout=30)
        slow_ready.clear()
        assert write_started.wait(timeout=30)
        fast.start()
        assert fast_ready.wait(timeout=30)
        assert not fast_done.wait(timeout=2)
        release_write.set()
        assert slow_done.wait(timeout=30)
        assert fast_done.wait(timeout=30)
        slow.join(timeout=30)
        fast.join(timeout=30)
        assert slow.exitcode == 0
        assert fast.exitcode == 0
        assert _published_hosts(output_path) == {
            "slow-a.example",
            "fast-b.example",
        }
    finally:
        release_write.set()
        for process in (slow, fast):
            if process.is_alive():
                process.terminate()
            if process.pid is not None:
                process.join(timeout=5)


async def test_concurrent_writers_never_publish_lost_update(tmp_path: Path) -> None:
    db_path = tmp_path / "traffic.sqlite3"
    output_path = tmp_path / "traefik-http.yml"
    await _create_schema(db_path)
    route_ids = [
        f"route-{worker}-{index}" for worker in range(3) for index in range(5)
    ]
    ops_per_worker = [
        [("upsert", f"route-{worker}-{index}") for index in range(5)]
        for worker in range(3)
    ]

    _run_workers(db_path, output_path, ops_per_worker)

    expected_hosts = {f"{route_id}.example" for route_id in route_ids}
    assert _published_hosts(output_path) == expected_hosts
    assert await _read_route_hosts(db_path) == expected_hosts
