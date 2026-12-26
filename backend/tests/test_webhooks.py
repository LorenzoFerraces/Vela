"""Signed GitHub webhook receiver and its configuration APIs."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.models import User


def _headers(
    payload: dict, secret: str, delivery_id: str, event: str = "push"
) -> dict[str, str]:
    body = json.dumps(payload, separators=(",", ":")).encode()
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {
        "X-Hub-Signature-256": f"sha256={digest}",
        "X-GitHub-Delivery": delivery_id,
        "X-GitHub-Event": event,
        "content-type": "application/json",
    }


def _rsa_pem() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")


def _skip_repo_claim_verification(monkeypatch) -> None:
    """Bypass GitHub claim verification in tests that are not about it."""

    async def skip(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        "app.api.routes.webhooks.verify_webhook_repo_claim", skip
    )


def _patch_github_api(
    monkeypatch,
    *,
    installation_repo_status: int = 200,
    user_repo_status: int = 200,
    installation_headers: dict[str, str] | None = None,
    user_headers: dict[str, str] | None = None,
    installation_body: dict | None = None,
    user_body: dict | None = None,
    mint_status: int = 201,
    mint_headers: dict[str, str] | None = None,
    installation_error: Exception | None = None,
    user_error: Exception | None = None,
    mint_error: Exception | None = None,
) -> None:
    """Serve the installation-token mint and repo checks from MockTransport."""
    from app.core import github_webhooks

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/access_tokens"):
            if mint_error is not None:
                raise mint_error
            return httpx.Response(
                mint_status,
                headers=mint_headers,
                json={"token": "ghs_installation"}
                if mint_status < 300
                else {"message": "mint failed"},
            )
        bearer = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if bearer == "ghs_installation":
            if installation_error is not None:
                raise installation_error
            return httpx.Response(
                installation_repo_status,
                headers=installation_headers,
                json=installation_body if installation_body is not None else {},
            )
        if user_error is not None:
            raise user_error
        return httpx.Response(
            user_repo_status,
            headers=user_headers,
            json=user_body if user_body is not None else {},
        )

    original_client = httpx.AsyncClient

    def patched_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(github_webhooks.httpx, "AsyncClient", patched_client)


def test_webhook_rejects_bad_signature(api_client, db_session_factory) -> None:
    import asyncio

    from app.core.security.secrets import encrypt_secret
    from app.db.models import GitHubAppInstall

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(GitHubAppInstall(
                app_id="123", private_key_encrypted=encrypt_secret("pem"),
                webhook_secret_encrypted=encrypt_secret("hook-secret"),
            ))
            await session.commit()

    asyncio.run(seed())
    response = api_client.post("/webhooks/github", content=b"{}", headers={"X-Hub-Signature-256": "sha256=bad", "X-GitHub-Delivery": "d1", "X-GitHub-Event": "push"})
    assert response.status_code == 400


def test_webhook_rejects_non_ascii_signature(api_client, db_session_factory) -> None:
    import asyncio

    from app.core.security.secrets import encrypt_secret
    from app.db.models import GitHubAppInstall

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(
                GitHubAppInstall(
                    app_id="123",
                    private_key_encrypted=encrypt_secret("pem"),
                    webhook_secret_encrypted=encrypt_secret("hook-secret"),
                )
            )
            await session.commit()

    asyncio.run(seed())
    # Raw bytes -> Starlette decodes the header as latin-1 into a non-ASCII str,
    # the case that used to raise TypeError inside hmac.compare_digest.
    response = api_client.post(
        "/webhooks/github",
        content=b"{}",
        headers={
            "X-Hub-Signature-256": b"sha256=\xff\xff",
            "X-GitHub-Delivery": "d-non-ascii",
            "X-GitHub-Event": "push",
        },
    )
    assert response.status_code == 400


def test_webhook_dedups_delivery_ids(
    api_client, db_session_factory, monkeypatch
) -> None:
    import asyncio
    import uuid

    from app.core.security.secrets import encrypt_secret
    from app.db.models import (
        GitHubAppInstall,
        GitHubAppInstallationId,
        GitHubWebhookConfig,
    )

    project_id = uuid.uuid4()

    async def seed() -> None:
        async with db_session_factory() as session:
            install = GitHubAppInstall(
                app_id="123", private_key_encrypted=encrypt_secret("pem"),
                webhook_secret_encrypted=encrypt_secret("hook-secret"),
            )
            session.add(install)
            await session.flush()
            session.add(GitHubAppInstallationId(
                app_install_id=install.id, project_id=project_id, installation_id="987",
            ))
            session.add(GitHubWebhookConfig(
                project_id=project_id, repo_full_name="org/repo", enabled=True,
                branch_filters=[], preview_enabled=False, preview_ttl_seconds=3600,
            ))
            await session.commit()

    asyncio.run(seed())

    async def fake_token(session, project_id, **kwargs) -> str:
        return "inst-token-dedup"

    monkeypatch.setattr("app.api.routes.webhooks.installation_token", fake_token)

    payload = {"repository": {"full_name": "org/repo"}, "ref": "refs/heads/main"}
    body = json.dumps(payload, separators=(",", ":")).encode()
    headers = _headers(payload, "hook-secret", "d-up-1")
    url = "/webhooks/github"
    first = api_client.post(url, content=body, headers=headers)
    second = api_client.post(url, content=body, headers=headers)
    assert first.json()["status"] == "received"
    assert second.json()["status"] == "duplicate"


def test_webhook_unconfigured_app_returns_503(api_client) -> None:
    response = api_client.post(
        "/webhooks/github",
        content=b"{}",
        headers={
            "X-Hub-Signature-256": "sha256=bad",
            "X-GitHub-Delivery": "d-none",
            "X-GitHub-Event": "push",
        },
    )
    assert response.status_code == 503


def test_webhook_ignores_unlisted_repo_and_branch(api_client, db_session_factory) -> None:
    import asyncio

    from app.core.security.secrets import encrypt_secret
    from app.db.models import GitHubAppInstall, GitHubWebhookConfig

    project_id = uuid.uuid4()

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(
                GitHubAppInstall(
                    app_id="123",
                    private_key_encrypted=encrypt_secret("pem"),
                    webhook_secret_encrypted=encrypt_secret("hook-secret"),
                )
            )
            session.add(
                GitHubWebhookConfig(
                    project_id=project_id,
                    repo_full_name="org/repo",
                    enabled=True,
                    branch_filters=["main"],
                    preview_enabled=False,
                    preview_ttl_seconds=3600,
                )
            )
            await session.commit()

    asyncio.run(seed())
    url = "/webhooks/github"
    other_repo = {"repository": {"full_name": "org/other"}, "ref": "refs/heads/main"}
    other_branch = {"repository": {"full_name": "org/repo"}, "ref": "refs/heads/dev"}
    assert (
        api_client.post(
            url,
            content=json.dumps(other_repo, separators=(",", ":")).encode(),
            headers=_headers(other_repo, "hook-secret", "d-other-repo"),
        ).json()["status"]
        == "ignored"
    )
    assert (
        api_client.post(
            url,
            content=json.dumps(other_branch, separators=(",", ":")).encode(),
            headers=_headers(other_branch, "hook-secret", "d-other-branch"),
        ).json()["status"]
        == "ignored"
    )


def test_app_config_is_admin_only(
    api_client: TestClient, provision_user
) -> None:
    _student, token = provision_user("student-webhook@example.com", role="student")
    with TestClient(api_client.app) as client:
        client.headers["Authorization"] = f"Bearer {token}"
        assert client.get("/api/settings/github-app").status_code == 403
        assert (
            client.put(
                "/api/settings/github-app",
                json={
                    "app_id": "9",
                    "private_key": "pem",
                    "webhook_secret": "hook-secret",
                },
            ).status_code
            == 403
        )


def test_app_config_stores_secrets_and_returns_metadata_only(
    api_client: TestClient, provision_user
) -> None:
    _, token = provision_user("admin-webhook@example.com", role="admin")
    with TestClient(api_client.app) as client:
        client.headers["Authorization"] = f"Bearer {token}"
        put = client.put(
            "/api/settings/github-app",
            json={
                "app_id": "123",
                "slug": "vela-app",
                "private_key": "super-secret-pem",
                "webhook_secret": "super-secret-hook",
            },
        )
        assert put.status_code == 200
        body = put.json()
        assert body["configured"] is True
        assert body["has_private_key"] is True
        assert body["has_webhook_secret"] is True
        assert "super-secret-pem" not in json.dumps(body)
        assert "super-secret-hook" not in json.dumps(body)
        stored = client.get("/api/settings/github-app").json()
        for field in ("configured", "app_id", "slug", "has_private_key", "has_webhook_secret"):
            assert stored[field] == body[field]
        assert stored["connected_at"] is not None


def test_project_webhook_config_requires_owner(
    api_client: TestClient,
    db_session_factory,
    seeded_user,
    provision_user,
) -> None:
    import asyncio

    from app.core.projects.repository import get_personal_project_id

    async def project_id() -> uuid.UUID:
        async with db_session_factory() as session:
            user = await session.get(User, seeded_user.id)
            return await get_personal_project_id(session, user)

    owner_project_id = asyncio.run(project_id())
    url = f"/api/projects/{owner_project_id}/github-webhook"
    _, other_token = provision_user("other-webhook@example.com")
    with TestClient(api_client.app) as client:
        client.headers["Authorization"] = f"Bearer {other_token}"
        assert client.get(url).status_code in (403, 404)
        assert client.put(url, json={"repo_full_name": "org/repo"}).status_code in (
            403,
            404,
        )

    body = {
        "repo_full_name": "org/repo",
        "enabled": True,
        "branch_filters": ["main"],
        "preview_enabled": True,
        "preview_ttl_seconds": 1800,
    }
    put = api_client.put(url, json=body)
    assert put.status_code == 200
    assert put.json()["branch_filters"] == ["main"]
    assert put.json()["preview_ttl_seconds"] == 1800
    assert api_client.get(url).json() == put.json()


def test_project_webhook_deliveries_lists_history(
    api_client: TestClient, db_session_factory, seeded_user
) -> None:
    import asyncio

    from app.core.projects.repository import get_personal_project_id
    from app.db.models import GitHubWebhookDelivery

    async def project_id() -> uuid.UUID:
        async with db_session_factory() as session:
            user = await session.get(User, seeded_user.id)
            return await get_personal_project_id(session, user)

    project_id_value = asyncio.run(project_id())

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(
                GitHubWebhookDelivery(
                    delivery_id="d-history",
                    project_id=project_id_value,
                    repo_full_name="org/repo",
                    event="push",
                    action=None,
                    branch="main",
                    status="received",
                )
            )
            await session.commit()

    asyncio.run(seed())
    entries = api_client.get(
        f"/api/projects/{project_id_value}/github-webhook/deliveries"
    ).json()
    assert len(entries) == 1
    assert entries[0]["delivery_id"] == "d-history"
    assert entries[0]["status"] == "received"


def test_webhook_routes_are_outside_api(api_client: TestClient) -> None:
    paths = cast(FastAPI, api_client.app).openapi()["paths"]
    assert "/webhooks/github" in paths
    assert not any(path.startswith("/api/webhooks") for path in paths)


def test_push_triggers_git_source_deploy(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    import asyncio

    from app.core.security.secrets import encrypt_secret
    from app.db.models import (
        GitHubAppInstall,
        GitHubAppInstallationId,
        GitHubWebhookConfig,
    )

    project_id = uuid.uuid4()

    async def seed() -> None:
        async with db_session_factory() as session:
            install = GitHubAppInstall(
                app_id="123", private_key_encrypted=encrypt_secret("pem"),
                webhook_secret_encrypted=encrypt_secret("hook-secret"),
            )
            session.add(install)
            await session.flush()
            session.add(GitHubAppInstallationId(
                app_install_id=install.id, project_id=project_id, installation_id="987",
            ))
            session.add(
                GitHubWebhookConfig(
                    project_id=project_id, repo_full_name="org/repo", enabled=True,
                    branch_filters=["main"], preview_enabled=False,
                    preview_ttl_seconds=3600, created_by_user_id=seeded_user.id,
                )
            )
            await session.commit()

    asyncio.run(seed())
    captured: list[object] = []

    async def fake_token(session, project_id, **kwargs) -> str:
        return "inst-token-push"

    async def capture_spawn(registry, job_id, worker, *worker_args) -> None:
        captured.append(worker_args)

    monkeypatch.setattr("app.api.routes.webhooks.installation_token", fake_token)
    monkeypatch.setattr("app.api.routes.webhooks.spawn_deploy_worker", capture_spawn)

    def push_payload(branch: str) -> dict:
        return {
            "repository": {
                "full_name": "org/repo",
                "clone_url": "https://github.com/org/repo.git",
            },
            "ref": f"refs/heads/{branch}",
            "after": "abc123def456",
        }

    url = "/webhooks/github"
    ignored = push_payload("dev")
    assert api_client.post(
        url,
        content=json.dumps(ignored, separators=(",", ":")).encode(),
        headers=_headers(ignored, "hook-secret", "push-dev"),
    ).json()["status"] == "ignored"
    assert captured == []

    matching = push_payload("main")
    assert api_client.post(
        url,
        content=json.dumps(matching, separators=(",", ":")).encode(),
        headers=_headers(matching, "hook-secret", "push-main"),
    ).json()["status"] == "received"
    assert len(captured) == 1
    args = captured[0]
    assert isinstance(args, tuple)
    run_body = args[3]
    assert run_body.source_kind == "git"
    assert run_body.git_url == "https://github.com/org/repo.git"
    assert run_body.git_branch == "abc123def456"
    assert args[10] == "inst-token-push"


def test_tag_push_is_ignored_without_branch_filters(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    import asyncio

    from app.core.security.secrets import encrypt_secret
    from app.db.models import (
        GitHubAppInstall,
        GitHubAppInstallationId,
        GitHubWebhookConfig,
    )

    project_id = uuid.uuid4()

    async def seed() -> None:
        async with db_session_factory() as session:
            install = GitHubAppInstall(
                app_id="123", private_key_encrypted=encrypt_secret("pem"),
                webhook_secret_encrypted=encrypt_secret("hook-secret"),
            )
            session.add(install)
            await session.flush()
            session.add(GitHubAppInstallationId(
                app_install_id=install.id, project_id=project_id, installation_id="987",
            ))
            session.add(
                GitHubWebhookConfig(
                    project_id=project_id, repo_full_name="org/repo", enabled=True,
                    branch_filters=[], preview_enabled=False,
                    preview_ttl_seconds=3600, created_by_user_id=seeded_user.id,
                )
            )
            await session.commit()

    asyncio.run(seed())
    captured: list[object] = []

    async def fake_token(session, project_id, **kwargs) -> str:
        return "inst-token-push"

    async def capture_spawn(registry, job_id, worker, *worker_args) -> None:
        captured.append(worker_args)

    monkeypatch.setattr("app.api.routes.webhooks.installation_token", fake_token)
    monkeypatch.setattr("app.api.routes.webhooks.spawn_deploy_worker", capture_spawn)

    payload = {
        "repository": {
            "full_name": "org/repo",
            "clone_url": "https://github.com/org/repo.git",
        },
        "ref": "refs/tags/v1",
        "after": "abc123def456",
    }
    response = api_client.post(
        "/webhooks/github",
        content=json.dumps(payload, separators=(",", ":")).encode(),
        headers=_headers(payload, "hook-secret", "push-tag"),
    )
    assert response.json()["status"] == "ignored"
    assert captured == []


def test_push_quota_gates_block_deploy(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    import asyncio

    from app.core.exceptions import (
        TeamComputeQuotaExceededError,
        TeamStorageQuotaExceededError,
    )
    from app.core.security.secrets import encrypt_secret
    from app.db.models import (
        GitHubAppInstall,
        GitHubAppInstallationId,
        GitHubWebhookConfig,
        GitHubWebhookDelivery,
    )

    project_id = uuid.uuid4()

    async def seed() -> None:
        async with db_session_factory() as session:
            install = GitHubAppInstall(
                app_id="123", private_key_encrypted=encrypt_secret("pem"),
                webhook_secret_encrypted=encrypt_secret("hook-secret"),
            )
            session.add(install)
            await session.flush()
            session.add(GitHubAppInstallationId(
                app_install_id=install.id, project_id=project_id, installation_id="987",
            ))
            session.add(
                GitHubWebhookConfig(
                    project_id=project_id, repo_full_name="org/repo", enabled=True,
                    branch_filters=[], preview_enabled=False,
                    preview_ttl_seconds=3600, created_by_user_id=seeded_user.id,
                )
            )
            await session.commit()

    asyncio.run(seed())
    captured: list[object] = []

    async def fake_token(session, project_id, **kwargs) -> str:
        return "inst-token-push"

    async def capture_spawn(registry, job_id, worker, *worker_args) -> None:
        captured.append(worker_args)

    monkeypatch.setattr("app.api.routes.webhooks.installation_token", fake_token)
    monkeypatch.setattr("app.api.routes.webhooks.spawn_deploy_worker", capture_spawn)

    payload = {
        "repository": {
            "full_name": "org/repo",
            "clone_url": "https://github.com/org/repo.git",
        },
        "ref": "refs/heads/main",
        "after": "abc123def456",
    }
    url = "/webhooks/github"
    body = json.dumps(payload, separators=(",", ":")).encode()

    async def over_compute(*args, **kwargs) -> None:
        raise TeamComputeQuotaExceededError("Team compute quota exceeded for running containers")

    monkeypatch.setattr(
        "app.api.routes.webhooks.enforce_team_compute_capacity", over_compute
    )
    assert api_client.post(
        url, content=body, headers=_headers(payload, "hook-secret", "push-compute-quota")
    ).json() == {"status": "failed"}

    async def restore_compute(*args, **kwargs) -> None:
        return None

    async def over_storage(*args, **kwargs) -> None:
        raise TeamStorageQuotaExceededError("Team storage quota exceeded")

    monkeypatch.setattr(
        "app.api.routes.webhooks.enforce_team_compute_capacity", restore_compute
    )
    monkeypatch.setattr(
        "app.api.routes.webhooks.enforce_team_storage_capacity", over_storage
    )
    assert api_client.post(
        url, content=body, headers=_headers(payload, "hook-secret", "push-storage-quota")
    ).json() == {"status": "failed"}
    assert captured == []

    async def delivery_errors() -> list[tuple[str, str | None]]:
        async with db_session_factory() as session:
            rows = (await session.execute(
                select(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id.in_(
                        ["push-compute-quota", "push-storage-quota"]
                    )
                )
            )).scalars().all()
            return [(row.status, row.error) for row in rows]

    assert all("quota" in (error or "").lower() for _, error in asyncio.run(delivery_errors()))
    assert all(status == "failed" for status, _ in asyncio.run(delivery_errors()))


def test_linked_installation_resolves_token_for_pr_event(
    api_client: TestClient, db_session_factory, seeded_user, provision_user, monkeypatch
) -> None:
    import asyncio

    import httpx
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from app.core import github_app
    from app.core.projects.repository import get_personal_project_id
    from app.core.security.secrets import encrypt_secret
    from app.db.models import (
        GitHubAppInstall,
        GitHubAppInstallationId,
        GitHubWebhookConfig,
    )

    async def resolve_project_id() -> uuid.UUID:
        async with db_session_factory() as session:
            user = await session.get(User, seeded_user.id)
            assert user is not None
            return await get_personal_project_id(session, user)

    project_id = asyncio.run(resolve_project_id())
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")
    _skip_repo_claim_verification(monkeypatch)

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(
                GitHubAppInstall(
                    app_id="12345",
                    private_key_encrypted=encrypt_secret(pem),
                    webhook_secret_encrypted=encrypt_secret("hook-secret"),
                )
            )
            session.add(
                GitHubWebhookConfig(
                    project_id=project_id,
                    repo_full_name="org/repo",
                    enabled=True,
                    preview_enabled=True,
                    preview_ttl_seconds=1800,
                    created_by_user_id=seeded_user.id,
                )
            )
            await session.commit()

    asyncio.run(seed())

    url = f"/api/projects/{project_id}/github-webhook/installation"
    _, other_token = provision_user("other-install@example.com")
    with TestClient(api_client.app) as other_client:
        other_client.headers["Authorization"] = f"Bearer {other_token}"
        assert other_client.put(url, json={"installation_id": "999"}).status_code in (403, 404)

    link = api_client.put(
        url, json={"installation_id": "987", "account_login": "org"}
    )
    assert link.status_code == 200
    assert link.json() == {
        "project_id": str(project_id),
        "installation_id": "987",
        "account_login": "org",
    }

    async def check_mapping() -> None:
        async with db_session_factory() as session:
            row = (await session.execute(
                select(GitHubAppInstallationId).where(
                    GitHubAppInstallationId.project_id == project_id
                )
            )).scalar_one()
            assert row.installation_id == "987"

    asyncio.run(check_mapping())

    # Re-linking the same project updates the existing mapping.
    updated = api_client.put(url, json={"installation_id": "988"})
    assert updated.json()["installation_id"] == "988"

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(201, json={"token": "ghs_linked"})

    original_client = httpx.AsyncClient

    def patched_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)  # type: ignore[assignment]
        return original_client(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(github_app.httpx, "AsyncClient", patched_client)

    captured: list[object] = []

    async def capture_spawn(registry, job_id, worker, *worker_args) -> None:
        captured.append(worker_args)

    monkeypatch.setattr("app.api.routes.webhooks.spawn_deploy_worker", capture_spawn)

    payload = {
        "action": "opened",
        "repository": {
            "full_name": "org/repo",
            "clone_url": "https://github.com/org/repo.git",
        },
        "pull_request": {
            "number": 7,
            "head": {
                "sha": "aaaabbbbcccc",
                "ref": "feature",
                "repo": {
                    "fork": False,
                    "clone_url": "https://github.com/org/repo.git",
                },
            },
        },
    }
    body = json.dumps(payload, separators=(",", ":")).encode()
    digest = hmac.new(b"hook-secret", body, hashlib.sha256).hexdigest()
    headers = {
        "X-Hub-Signature-256": f"sha256={digest}",
        "X-GitHub-Delivery": "pr-linked-install",
        "X-GitHub-Event": "pull_request",
        "content-type": "application/json",
    }
    response = api_client.post(
        "/webhooks/github", content=body, headers=headers
    )
    assert response.json()["status"] == "received"
    assert len(captured) == 1
    args = captured[0]
    assert isinstance(args, tuple)
    assert args[10] == "ghs_linked"
    assert requests[0].url.path == "/app/installations/988/access_tokens"



def test_webhook_resolves_project_from_installation(api_client, db_session_factory) -> None:
    import asyncio

    from app.core.security.secrets import encrypt_secret
    from app.db.models import (
        GitHubAppInstall,
        GitHubAppInstallationId,
        GitHubWebhookConfig,
        GitHubWebhookDelivery,
    )

    project_id = uuid.uuid4()

    async def seed() -> None:
        async with db_session_factory() as session:
            install = GitHubAppInstall(
                app_id="123",
                private_key_encrypted=encrypt_secret("pem"),
                webhook_secret_encrypted=encrypt_secret("hook-secret"),
            )
            session.add(install)
            await session.flush()
            session.add(
                GitHubAppInstallationId(
                    app_install_id=install.id,
                    project_id=project_id,
                    installation_id="987",
                )
            )
            session.add(
                GitHubWebhookConfig(
                    project_id=project_id,
                    repo_full_name="org/repo",
                    enabled=True,
                    branch_filters=[],
                    preview_enabled=False,
                    preview_ttl_seconds=3600,
                )
            )
            await session.commit()

    asyncio.run(seed())
    payload = {"installation": {"id": 987}, "repository": {"full_name": "org/repo"}}
    body = json.dumps(payload, separators=(",", ":")).encode()
    response = api_client.post(
        "/webhooks/github",
        content=body,
        headers=_headers(payload, "hook-secret", "d-resolve", event="ping"),
    )
    assert response.json()["status"] == "received"

    async def check() -> None:
        async with db_session_factory() as session:
            row = (
                await session.execute(
                    select(GitHubWebhookDelivery).where(
                        GitHubWebhookDelivery.delivery_id == "d-resolve"
                    )
                )
            ).scalar_one()
            assert row.project_id == project_id

    asyncio.run(check())


def test_webhook_ignores_unknown_installation(api_client, db_session_factory) -> None:
    import asyncio

    from app.core.security.secrets import encrypt_secret
    from app.db.models import GitHubAppInstall, GitHubWebhookConfig

    project_id = uuid.uuid4()

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(
                GitHubAppInstall(
                    app_id="123",
                    private_key_encrypted=encrypt_secret("pem"),
                    webhook_secret_encrypted=encrypt_secret("hook-secret"),
                )
            )
            session.add(
                GitHubWebhookConfig(
                    project_id=project_id,
                    repo_full_name="org/repo",
                    enabled=True,
                    branch_filters=[],
                    preview_enabled=False,
                    preview_ttl_seconds=3600,
                )
            )
            await session.commit()

    asyncio.run(seed())
    payload = {"installation": {"id": 999}, "repository": {"full_name": "org/repo"}}
    response = api_client.post(
        "/webhooks/github",
        content=json.dumps(payload, separators=(",", ":")).encode(),
        headers=_headers(payload, "hook-secret", "d-unknown-install", event="ping"),
    )
    assert response.json() == {"status": "ignored"}


def test_webhook_rejects_wrong_installation_target(api_client, db_session_factory) -> None:
    import asyncio

    from app.core.security.secrets import encrypt_secret
    from app.db.models import GitHubAppInstall

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(
                GitHubAppInstall(
                    app_id="123",
                    private_key_encrypted=encrypt_secret("pem"),
                    webhook_secret_encrypted=encrypt_secret("hook-secret"),
                )
            )
            await session.commit()

    asyncio.run(seed())
    payload = {"installation": {"id": 987}}
    headers = _headers(payload, "hook-secret", "d-wrong-target", event="ping")
    headers["X-GitHub-Hook-Installation-Target-Type"] = "integration"
    headers["X-GitHub-Hook-Installation-Target-ID"] = "999"
    response = api_client.post(
        "/webhooks/github",
        content=json.dumps(payload, separators=(",", ":")).encode(),
        headers=headers,
    )
    assert response.status_code == 400


def test_webhook_without_installation_or_repository_is_ignored(
    api_client, db_session_factory
) -> None:
    import asyncio

    from app.core.security.secrets import encrypt_secret
    from app.db.models import GitHubAppInstall

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(
                GitHubAppInstall(
                    app_id="123",
                    private_key_encrypted=encrypt_secret("pem"),
                    webhook_secret_encrypted=encrypt_secret("hook-secret"),
                )
            )
            await session.commit()

    asyncio.run(seed())
    payload: dict = {}
    response = api_client.post(
        "/webhooks/github",
        content=b"{}",
        headers=_headers(payload, "hook-secret", "d-empty", event="ping"),
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}


def _seed_shared_installation(
    db_session_factory,
    projects: list[tuple[uuid.UUID, str, bool]],
    installation_id: str = "987",
) -> None:
    """Seed one App install serving several projects under one installation ID."""
    import asyncio

    from app.core.security.secrets import encrypt_secret
    from app.db.models import (
        GitHubAppInstall,
        GitHubAppInstallationId,
        GitHubWebhookConfig,
    )

    async def seed() -> None:
        async with db_session_factory() as session:
            install = GitHubAppInstall(
                app_id="123",
                private_key_encrypted=encrypt_secret("pem"),
                webhook_secret_encrypted=encrypt_secret("hook-secret"),
            )
            session.add(install)
            await session.flush()
            for project_id, repo_full_name, enabled in projects:
                session.add(
                    GitHubAppInstallationId(
                        app_install_id=install.id,
                        project_id=project_id,
                        installation_id=installation_id,
                    )
                )
                session.add(
                    GitHubWebhookConfig(
                        project_id=project_id,
                        repo_full_name=repo_full_name,
                        enabled=enabled,
                        branch_filters=[],
                        preview_enabled=False,
                        preview_ttl_seconds=3600,
                    )
                )
            await session.commit()

    asyncio.run(seed())


def _post_ping(
    api_client: TestClient,
    delivery_id: str,
    repo_full_name: str,
    installation_id: int | None = 987,
):
    payload: dict = {"repository": {"full_name": repo_full_name}}
    if installation_id is not None:
        payload["installation"] = {"id": installation_id}
    return api_client.post(
        "/webhooks/github",
        content=json.dumps(payload, separators=(",", ":")).encode(),
        headers=_headers(payload, "hook-secret", delivery_id, event="ping"),
    )


def _landed_deliveries(db_session_factory, delivery_ids: list[str]) -> list:
    import asyncio

    from app.db.models import GitHubWebhookDelivery

    async def fetch():
        async with db_session_factory() as session:
            return (
                await session.execute(
                    select(GitHubWebhookDelivery).where(
                        GitHubWebhookDelivery.delivery_id.in_(delivery_ids)
                    )
                )
            ).scalars().all()

    return asyncio.run(fetch())


def test_webhook_resolves_repo_per_project_under_shared_installation(
    api_client, db_session_factory
) -> None:
    project_a, project_b = uuid.uuid4(), uuid.uuid4()
    _seed_shared_installation(
        db_session_factory,
        [(project_a, "org/alpha", True), (project_b, "org/beta", True)],
    )
    assert _post_ping(api_client, "d-shared-a", "org/alpha").json() == {
        "status": "received"
    }
    assert _post_ping(api_client, "d-shared-b", "org/beta").json() == {
        "status": "received"
    }
    landed = {
        row.delivery_id: row.project_id
        for row in _landed_deliveries(
            db_session_factory, ["d-shared-a", "d-shared-b"]
        )
    }
    assert landed == {"d-shared-a": project_a, "d-shared-b": project_b}


def test_webhook_ignores_ambiguous_installation_repo_match(
    api_client, db_session_factory
) -> None:
    _seed_shared_installation(
        db_session_factory,
        [(uuid.uuid4(), "org/repo", True), (uuid.uuid4(), "org/repo", True)],
    )
    response = _post_ping(api_client, "d-ambiguous", "org/repo")
    assert response.status_code == 200
    assert response.json() == {"status": "ignored"}
    assert _landed_deliveries(db_session_factory, ["d-ambiguous"]) == []


def test_webhook_ignores_disabled_project_config_with_mapping(
    api_client, db_session_factory
) -> None:
    _seed_shared_installation(
        db_session_factory, [(uuid.uuid4(), "org/repo", False)]
    )
    response = _post_ping(api_client, "d-disabled", "org/repo")
    assert response.json() == {"status": "ignored"}
    assert _landed_deliveries(db_session_factory, ["d-disabled"]) == []


def test_webhook_ignores_ambiguous_legacy_repo_match(
    api_client, db_session_factory
) -> None:
    import asyncio

    from app.core.security.secrets import encrypt_secret
    from app.db.models import (
        GitHubAppInstall,
        GitHubAppInstallationId,
        GitHubWebhookConfig,
    )

    async def seed() -> None:
        async with db_session_factory() as session:
            install = GitHubAppInstall(
                app_id="123",
                private_key_encrypted=encrypt_secret("pem"),
                webhook_secret_encrypted=encrypt_secret("hook-secret"),
            )
            session.add(install)
            await session.flush()
            for _ in range(2):
                project_id = uuid.uuid4()
                session.add(
                    GitHubAppInstallationId(
                        app_install_id=install.id,
                        project_id=project_id,
                        installation_id="987",
                    )
                )
                session.add(
                    GitHubWebhookConfig(
                        project_id=project_id,
                        repo_full_name="org/repo",
                        enabled=True,
                        branch_filters=[],
                        preview_enabled=False,
                        preview_ttl_seconds=3600,
                    )
                )
            await session.commit()

    asyncio.run(seed())
    response = _post_ping(api_client, "d-legacy-ambiguous", "org/repo", installation_id=None)
    assert response.json() == {"status": "ignored"}
    assert _landed_deliveries(db_session_factory, ["d-legacy-ambiguous"]) == []


def test_webhook_rejects_supplied_invalid_installation_without_legacy_fallback(
    api_client, db_session_factory
) -> None:
    import asyncio

    from app.core.security.secrets import encrypt_secret
    from app.db.models import (
        GitHubAppInstall,
        GitHubAppInstallationId,
        GitHubWebhookConfig,
    )

    project_id = uuid.uuid4()

    async def seed() -> None:
        async with db_session_factory() as session:
            install = GitHubAppInstall(
                app_id="123",
                private_key_encrypted=encrypt_secret("pem"),
                webhook_secret_encrypted=encrypt_secret("hook-secret"),
            )
            session.add(install)
            await session.flush()
            session.add(
                GitHubAppInstallationId(
                    app_install_id=install.id,
                    project_id=project_id,
                    installation_id="987",
                )
            )
            session.add(
                GitHubWebhookConfig(
                    project_id=project_id,
                    repo_full_name="org/repo",
                    enabled=True,
                    branch_filters=[],
                    preview_enabled=False,
                    preview_ttl_seconds=3600,
                )
            )
            await session.commit()

    asyncio.run(seed())
    for delivery_id, installation in (
        ("d-invalid-empty", {}),
        ("d-invalid-zero", {"id": 0}),
        ("d-invalid-string", {"id": "not-a-number"}),
    ):
        payload = {
            "installation": installation,
            "repository": {"full_name": "org/repo"},
        }
        response = api_client.post(
            "/webhooks/github",
            content=json.dumps(payload, separators=(",", ":")).encode(),
            headers=_headers(payload, "hook-secret", delivery_id, event="ping"),
        )
        assert response.json() == {"status": "ignored"}
    assert _landed_deliveries(
        db_session_factory,
        ["d-invalid-empty", "d-invalid-zero", "d-invalid-string"],
    ) == []

    legacy = {"repository": {"full_name": "org/repo"}}
    legacy_response = api_client.post(
        "/webhooks/github",
        content=json.dumps(legacy, separators=(",", ":")).encode(),
        headers=_headers(legacy, "hook-secret", "d-legacy-valid", event="ping"),
    )
    assert legacy_response.json() == {"status": "received"}

    null_installation = {"installation": None, "repository": {"full_name": "org/repo"}}
    null_response = api_client.post(
        "/webhooks/github",
        content=json.dumps(null_installation, separators=(",", ":")).encode(),
        headers=_headers(
            null_installation, "hook-secret", "d-legacy-null", event="ping"
        ),
    )
    assert null_response.json() == {"status": "received"}


def test_project_webhook_config_saves_installation_atomically(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    import asyncio

    from app.core.projects.repository import get_personal_project_id
    from app.core.security.secrets import encrypt_secret
    from app.db.models import GitHubAppInstall, GitHubAppInstallationId

    _skip_repo_claim_verification(monkeypatch)

    async def seed() -> uuid.UUID:
        async with db_session_factory() as session:
            user = await session.get(User, seeded_user.id)
            assert user is not None
            project_id = await get_personal_project_id(session, user)
            session.add(
                GitHubAppInstall(
                    app_id="123",
                    private_key_encrypted=encrypt_secret("pem"),
                    webhook_secret_encrypted=encrypt_secret("hook-secret"),
                )
            )
            await session.commit()
            return project_id

    project_id = asyncio.run(seed())
    url = f"/api/projects/{project_id}/github-webhook"
    body = {
        "repo_full_name": "org/repo",
        "enabled": True,
        "branch_filters": [],
        "preview_enabled": False,
        "preview_ttl_seconds": 3600,
        "installation_id": "987",
        "account_login": "org",
    }
    put = api_client.put(url, json=body)
    assert put.status_code == 200
    assert put.json()["installation_id"] == "987"
    assert put.json()["account_login"] == "org"
    assert api_client.get(url).json() == put.json()

    async def check_mapping() -> None:
        async with db_session_factory() as session:
            mapping = (
                await session.execute(
                    select(GitHubAppInstallationId).where(
                        GitHubAppInstallationId.project_id == project_id
                    )
                )
            ).scalar_one()
            assert mapping.installation_id == "987"

    asyncio.run(check_mapping())


def test_competing_project_cannot_block_installation_repo_route(
    api_client, db_session_factory, seeded_user, provision_user, monkeypatch
) -> None:
    import asyncio

    from app.core.projects.repository import get_personal_project_id
    from app.core.security.secrets import encrypt_secret
    from app.db.models import GitHubAppInstall, GitHubWebhookDelivery

    _skip_repo_claim_verification(monkeypatch)
    other_user, other_token = provision_user("competing-webhook@example.com")

    async def seed() -> tuple[uuid.UUID, uuid.UUID]:
        async with db_session_factory() as session:
            owner = await session.get(User, seeded_user.id)
            other = await session.get(User, other_user.id)
            assert owner is not None and other is not None
            session.add(
                GitHubAppInstall(
                    app_id="123",
                    private_key_encrypted=encrypt_secret("pem"),
                    webhook_secret_encrypted=encrypt_secret("hook-secret"),
                )
            )
            await session.commit()
            return (
                await get_personal_project_id(session, owner),
                await get_personal_project_id(session, other),
            )

    project_a, project_b = asyncio.run(seed())
    config_body = {
        "repo_full_name": "org/repo",
        "enabled": True,
        "branch_filters": [],
        "preview_enabled": False,
        "preview_ttl_seconds": 3600,
        "installation_id": "987",
    }
    claimed = api_client.put(
        f"/api/projects/{project_a}/github-webhook", json=config_body
    )
    assert claimed.status_code == 200

    with TestClient(api_client.app) as other_client:
        other_client.headers["Authorization"] = f"Bearer {other_token}"
        competing = other_client.put(
            f"/api/projects/{project_b}/github-webhook", json=config_body
        )
        assert competing.status_code == 409
        assert "already routed" in competing.json()["detail"].lower()

    response = _post_ping(api_client, "d-claim-protected", "org/repo")
    assert response.json() == {"status": "received"}

    async def delivery_project() -> uuid.UUID:
        async with db_session_factory() as session:
            row = (
                await session.execute(
                    select(GitHubWebhookDelivery).where(
                        GitHubWebhookDelivery.delivery_id == "d-claim-protected"
                    )
                )
            ).scalar_one()
            return row.project_id

    assert asyncio.run(delivery_project()) == project_a


def _seed_app_install(db_session_factory, seeded_user) -> uuid.UUID:
    """Seed the App install and return the seeded user's personal project."""
    import asyncio

    from app.core.projects.repository import get_personal_project_id
    from app.core.security.secrets import encrypt_secret
    from app.db.models import GitHubAppInstall

    async def seed() -> uuid.UUID:
        async with db_session_factory() as session:
            user = await session.get(User, seeded_user.id)
            assert user is not None
            project_id = await get_personal_project_id(session, user)
            session.add(
                GitHubAppInstall(
                    app_id="123",
                    private_key_encrypted=encrypt_secret(_rsa_pem()),
                    webhook_secret_encrypted=encrypt_secret("hook-secret"),
                )
            )
            await session.commit()
            return project_id

    return asyncio.run(seed())


def _link_github_identity(
    db_session_factory, user_id, token: str = "ghp_claimer"
) -> None:
    import asyncio

    from app.core.security.secrets import encrypt_secret
    from app.db.models import UserOAuthIdentity

    async def link() -> None:
        async with db_session_factory() as session:
            session.add(
                UserOAuthIdentity(
                    user_id=user_id,
                    provider="github",
                    provider_subject="claimer-subject",
                    username="claimer",
                    access_token_encrypted=encrypt_secret(token),
                )
            )
            await session.commit()

    asyncio.run(link())


def _seed_linked_webhook_claim(
    db_session_factory,
    user,
    *,
    repo_full_name: str = "Org/Old",
    installation_id: str = "111",
) -> uuid.UUID:
    """Seed an App install, linked project mapping, and enabled config."""
    import asyncio

    from app.core.projects.repository import get_personal_project_id
    from app.core.security.secrets import encrypt_secret
    from app.db.models import (
        GitHubAppInstall,
        GitHubAppInstallationId,
        GitHubWebhookConfig,
    )

    async def seed() -> uuid.UUID:
        async with db_session_factory() as session:
            stored_user = await session.get(User, user.id)
            assert stored_user is not None
            project_id = await get_personal_project_id(session, stored_user)
            install = GitHubAppInstall(
                app_id="123",
                private_key_encrypted=encrypt_secret(_rsa_pem()),
                webhook_secret_encrypted=encrypt_secret("hook-secret"),
            )
            session.add(install)
            await session.flush()
            session.add(
                GitHubAppInstallationId(
                    app_install_id=install.id,
                    project_id=project_id,
                    installation_id=installation_id,
                )
            )
            session.add(
                GitHubWebhookConfig(
                    project_id=project_id,
                    repo_full_name=repo_full_name,
                    enabled=True,
                    branch_filters=[],
                    preview_enabled=False,
                    preview_ttl_seconds=3600,
                    created_by_user_id=stored_user.id,
                )
            )
            await session.commit()
            return project_id

    return asyncio.run(seed())


def test_webhook_config_normalizes_repo_on_write(
    api_client, db_session_factory, seeded_user
) -> None:
    project_id = _seed_app_install(db_session_factory, seeded_user)
    response = api_client.put(
        f"/api/projects/{project_id}/github-webhook",
        json={"repo_full_name": "  Org/Repo  ", "enabled": False},
    )
    assert response.status_code == 200
    assert response.json()["repo_full_name"] == "org/repo"
    assert api_client.get(
        f"/api/projects/{project_id}/github-webhook"
    ).json()["repo_full_name"] == "org/repo"


def test_case_insensitive_route_matches_mixed_case_config(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    import asyncio

    from app.db.models import (
        GitHubAppInstall,
        GitHubAppInstallationId,
        GitHubWebhookConfig,
        GitHubWebhookDelivery,
    )

    project_id = _seed_app_install(db_session_factory, seeded_user)
    _patch_github_api(monkeypatch)

    async def seed_mixed_case() -> None:
        async with db_session_factory() as session:
            install = (await session.execute(select(GitHubAppInstall))).scalar_one()
            session.add(
                GitHubAppInstallationId(
                    app_install_id=install.id,
                    project_id=project_id,
                    installation_id="987",
                )
            )
            session.add(
                GitHubWebhookConfig(
                    project_id=project_id,
                    repo_full_name="Org/Repo",
                    enabled=True,
                    branch_filters=[],
                    preview_enabled=True,
                    preview_ttl_seconds=60,
                )
            )
            await session.commit()

    asyncio.run(seed_mixed_case())
    payload = {
        "installation": {"id": 987},
        "repository": {
            "full_name": "org/repo",
            "clone_url": "https://github.com/org/repo.git",
        },
        "ref": "refs/heads/main",
        "after": "abc",
    }
    response = api_client.post(
        "/webhooks/github",
        content=json.dumps(payload, separators=(",", ":")).encode(),
        headers=_headers(payload, "hook-secret", "d-mixed-case"),
    )
    assert response.json() == {"status": "received"}

    async def delivery_repo() -> str | None:
        async with db_session_factory() as session:
            row = (
                await session.execute(
                    select(GitHubWebhookDelivery).where(
                        GitHubWebhookDelivery.delivery_id == "d-mixed-case"
                    )
                )
            ).scalar_one()
            return row.repo_full_name

    assert asyncio.run(delivery_repo()) == "org/repo"


def test_staged_enabled_unlinked_config_saves_but_is_ignored(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    project_id = _seed_app_install(db_session_factory, seeded_user)
    _patch_github_api(monkeypatch)
    put = api_client.put(
        f"/api/projects/{project_id}/github-webhook",
        json={"repo_full_name": "Org/Staged", "enabled": True},
    )
    assert put.status_code == 200
    assert put.json()["repo_full_name"] == "org/staged"
    assert put.json()["enabled"] is True
    assert put.json()["installation_id"] is None

    legacy = {
        "repository": {"full_name": "org/staged"},
        "ref": "refs/heads/main",
    }
    legacy_response = api_client.post(
        "/webhooks/github",
        content=json.dumps(legacy, separators=(",", ":")).encode(),
        headers=_headers(legacy, "hook-secret", "d-staged-legacy"),
    )
    assert legacy_response.json() == {"status": "ignored"}

    installation = {
        "installation": {"id": 987},
        "repository": {"full_name": "org/staged"},
        "ref": "refs/heads/main",
    }
    installation_response = api_client.post(
        "/webhooks/github",
        content=json.dumps(installation, separators=(",", ":")).encode(),
        headers=_headers(installation, "hook-secret", "d-staged-installation"),
    )
    assert installation_response.json() == {"status": "ignored"}
    assert _landed_deliveries(
        db_session_factory, ["d-staged-legacy", "d-staged-installation"]
    ) == []


def test_legacy_route_requires_linked_mapping_for_current_app(
    api_client, db_session_factory
) -> None:
    import asyncio

    from app.core.security.secrets import encrypt_secret
    from app.db.models import (
        GitHubAppInstall,
        GitHubAppInstallationId,
        GitHubWebhookConfig,
    )

    project_id = uuid.uuid4()

    async def seed() -> None:
        async with db_session_factory() as session:
            install = GitHubAppInstall(
                app_id="123",
                private_key_encrypted=encrypt_secret("pem"),
                webhook_secret_encrypted=encrypt_secret("hook-secret"),
            )
            session.add(install)
            await session.flush()
            session.add(
                GitHubAppInstallationId(
                    app_install_id=uuid.uuid4(),
                    project_id=project_id,
                    installation_id="987",
                )
            )
            session.add(
                GitHubWebhookConfig(
                    project_id=project_id,
                    repo_full_name="org/repo",
                    enabled=True,
                    branch_filters=[],
                    preview_enabled=False,
                    preview_ttl_seconds=3600,
                )
            )
            await session.commit()

    asyncio.run(seed())
    response = _post_ping(
        api_client, "d-legacy-other-app", "org/repo", installation_id=None
    )
    assert response.json() == {"status": "ignored"}
    assert _landed_deliveries(db_session_factory, ["d-legacy-other-app"]) == []


def test_legacy_route_matches_mixed_case_stored_repo(
    api_client, db_session_factory
) -> None:
    import asyncio

    from app.core.security.secrets import encrypt_secret
    from app.db.models import (
        GitHubAppInstall,
        GitHubAppInstallationId,
        GitHubWebhookConfig,
    )

    project_id = uuid.uuid4()

    async def seed() -> None:
        async with db_session_factory() as session:
            install = GitHubAppInstall(
                app_id="123",
                private_key_encrypted=encrypt_secret("pem"),
                webhook_secret_encrypted=encrypt_secret("hook-secret"),
            )
            session.add(install)
            await session.flush()
            session.add(
                GitHubAppInstallationId(
                    app_install_id=install.id,
                    project_id=project_id,
                    installation_id="987",
                )
            )
            session.add(
                GitHubWebhookConfig(
                    project_id=project_id,
                    repo_full_name="Org/Repo",
                    enabled=True,
                    branch_filters=[],
                    preview_enabled=False,
                    preview_ttl_seconds=3600,
                )
            )
            await session.commit()

    asyncio.run(seed())
    response = _post_ping(
        api_client, "d-legacy-mixed", "org/repo", installation_id=None
    )
    assert response.json() == {"status": "received"}
    landed = _landed_deliveries(db_session_factory, ["d-legacy-mixed"])
    assert [row.project_id for row in landed] == [project_id]


def test_webhook_claim_conflict_is_case_insensitive(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    import asyncio

    from app.db.models import (
        GitHubAppInstall,
        GitHubAppInstallationId,
        GitHubWebhookConfig,
    )

    project_b = _seed_app_install(db_session_factory, seeded_user)
    _patch_github_api(monkeypatch)
    project_a = uuid.uuid4()

    async def seed_competitor() -> None:
        async with db_session_factory() as session:
            install = (await session.execute(select(GitHubAppInstall))).scalar_one()
            session.add(
                GitHubAppInstallationId(
                    app_install_id=install.id,
                    project_id=project_a,
                    installation_id="987",
                )
            )
            session.add(
                GitHubWebhookConfig(
                    project_id=project_a,
                    repo_full_name="Org/Repo",
                    enabled=True,
                    branch_filters=[],
                    preview_enabled=False,
                    preview_ttl_seconds=3600,
                )
            )
            await session.commit()

    asyncio.run(seed_competitor())
    response = api_client.put(
        f"/api/projects/{project_b}/github-webhook",
        json={
            "repo_full_name": "org/repo",
            "enabled": True,
            "installation_id": "987",
        },
    )
    assert response.status_code == 409
    assert "already routed" in response.json()["detail"].lower()
    stored = api_client.get(
        f"/api/projects/{project_b}/github-webhook"
    ).json()
    assert stored["repo_full_name"] is None
    assert stored["installation_id"] is None


def _seed_preview_claim(
    db_session_factory, project_id, *, created_by_user_id=None
) -> None:
    import asyncio
    from datetime import UTC, datetime, timedelta

    from app.db.models import (
        GitHubAppInstall,
        GitHubAppInstallationId,
        GitHubWebhookConfig,
        PreviewDeploy,
    )

    async def seed() -> None:
        async with db_session_factory() as session:
            install = (await session.execute(select(GitHubAppInstall))).scalar_one()
            session.add(
                GitHubAppInstallationId(
                    app_install_id=install.id,
                    project_id=project_id,
                    installation_id="987",
                )
            )
            session.add(
                GitHubWebhookConfig(
                    project_id=project_id,
                    repo_full_name="org/repo",
                    enabled=True,
                    branch_filters=[],
                    preview_enabled=True,
                    preview_ttl_seconds=1800,
                    created_by_user_id=created_by_user_id,
                )
            )
            session.add(
                PreviewDeploy(
                    project_id=project_id,
                    repo_full_name="Org/Repo",
                    pr_number=21,
                    head_sha="oldsha123",
                    container_id="old-container",
                    container_name="pr-21-oldsha12",
                    route_host="old.example.test",
                    expires_at=datetime.now(UTC) + timedelta(minutes=5),
                    status="deployed",
                )
            )
            await session.commit()

    asyncio.run(seed())


def test_mixed_case_preview_is_closed_by_normalized_delivery(
    api_client, db_session_factory, seeded_user
) -> None:
    import asyncio

    from app.db.models import PreviewDeploy

    project_id = _seed_app_install(db_session_factory, seeded_user)
    _seed_preview_claim(db_session_factory, project_id)
    payload = {
        "action": "closed",
        "installation": {"id": 987},
        "repository": {"full_name": "org/repo"},
        "pull_request": {"number": 21},
    }
    response = api_client.post(
        "/webhooks/github",
        content=json.dumps(payload, separators=(",", ":")).encode(),
        headers=_headers(
            payload, "hook-secret", "d-mixed-close", event="pull_request"
        ),
    )
    assert response.json() == {"status": "received"}

    async def preview_state() -> tuple[str, object]:
        async with db_session_factory() as session:
            row = (
                await session.execute(
                    select(PreviewDeploy).where(
                        PreviewDeploy.project_id == project_id,
                        PreviewDeploy.pr_number == 21,
                    )
                )
            ).scalar_one()
            return row.status, row.closed_at

    status, closed_at = asyncio.run(preview_state())
    assert status == "closed"
    assert closed_at is not None


def test_synchronize_matches_mixed_case_preview(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    import asyncio

    from app.db.models import PreviewDeploy

    project_id = _seed_app_install(db_session_factory, seeded_user)
    _seed_preview_claim(
        db_session_factory, project_id, created_by_user_id=seeded_user.id
    )
    _patch_github_api(monkeypatch)
    captured: list[object] = []

    async def capture_spawn(registry, job_id, worker, *worker_args) -> None:
        captured.append(worker_args)

    monkeypatch.setattr("app.api.routes.webhooks.spawn_deploy_worker", capture_spawn)
    payload = {
        "action": "synchronize",
        "installation": {"id": 987},
        "repository": {
            "full_name": "org/repo",
            "clone_url": "https://github.com/org/repo.git",
        },
        "pull_request": {
            "number": 21,
            "head": {
                "sha": "newsha456",
                "repo": {
                    "fork": False,
                    "clone_url": "https://github.com/org/repo.git",
                },
            },
        },
    }
    response = api_client.post(
        "/webhooks/github",
        content=json.dumps(payload, separators=(",", ":")).encode(),
        headers=_headers(
            payload, "hook-secret", "d-mixed-sync", event="pull_request"
        ),
    )
    assert response.json() == {"status": "received"}
    assert len(captured) == 1

    async def preview_rows() -> list[PreviewDeploy]:
        async with db_session_factory() as session:
            return list(
                (
                    await session.execute(
                        select(PreviewDeploy).where(
                            PreviewDeploy.project_id == project_id
                        )
                    )
                ).scalars().all()
            )

    rows = asyncio.run(preview_rows())
    assert len(rows) == 1
    assert rows[0].repo_full_name == "org/repo"
    assert rows[0].head_sha == "newsha456"
    assert rows[0].status == "pending"


def test_webhook_claim_rejected_when_installation_cannot_read_repo(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    project_id = _seed_app_install(db_session_factory, seeded_user)
    _patch_github_api(monkeypatch, installation_repo_status=404)

    put = api_client.put(
        f"/api/projects/{project_id}/github-webhook",
        json={
            "repo_full_name": "org/repo",
            "enabled": True,
            "installation_id": "987",
        },
    )
    assert put.status_code == 403
    assert "org/repo" in put.json()["detail"]
    # The rejected claim must not persist: no config row, no mapping.
    stored = api_client.get(f"/api/projects/{project_id}/github-webhook").json()
    assert stored["enabled"] is False
    assert stored["repo_full_name"] is None
    assert stored["installation_id"] is None


def test_webhook_claim_rejected_when_claimer_cannot_read_repo(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    import asyncio

    from app.core.security.secrets import encrypt_secret
    from app.db.models import UserOAuthIdentity

    project_id = _seed_app_install(db_session_factory, seeded_user)

    async def link_identity() -> None:
        async with db_session_factory() as session:
            session.add(
                UserOAuthIdentity(
                    user_id=seeded_user.id,
                    provider="github",
                    provider_subject="claimer-subject",
                    username="claimer",
                    access_token_encrypted=encrypt_secret("ghp_claimer"),
                )
            )
            await session.commit()

    asyncio.run(link_identity())
    _patch_github_api(monkeypatch, user_repo_status=404)

    put = api_client.put(
        f"/api/projects/{project_id}/github-webhook",
        json={
            "repo_full_name": "org/repo",
            "enabled": True,
            "installation_id": "987",
        },
    )
    assert put.status_code == 403
    assert "cannot access" in put.json()["detail"]


def test_webhook_claim_allows_admin_without_github_identity(
    api_client: TestClient, db_session_factory, provision_user, monkeypatch
) -> None:
    import asyncio

    from app.core.projects.repository import get_personal_project_id
    from app.core.security.secrets import encrypt_secret
    from app.db.models import GitHubAppInstall

    admin_user, admin_token = provision_user(
        "admin-webhook-claim@example.com", role="admin"
    )

    async def seed() -> uuid.UUID:
        async with db_session_factory() as session:
            user = await session.get(User, admin_user.id)
            assert user is not None
            project_id = await get_personal_project_id(session, user)
            session.add(
                GitHubAppInstall(
                    app_id="123",
                    private_key_encrypted=encrypt_secret(_rsa_pem()),
                    webhook_secret_encrypted=encrypt_secret("hook-secret"),
                )
            )
            await session.commit()
            return project_id

    project_id = asyncio.run(seed())
    _patch_github_api(monkeypatch)

    with TestClient(api_client.app) as client:
        client.headers["Authorization"] = f"Bearer {admin_token}"
        put = client.put(
            f"/api/projects/{project_id}/github-webhook",
            json={
                "repo_full_name": "org/repo",
                "enabled": True,
                "installation_id": "987",
            },
        )
    assert put.status_code == 200
    assert put.json()["installation_id"] == "987"


def test_installation_link_rejected_without_claimer_identity(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    """The installation endpoint verifies claims on first link too."""
    import asyncio

    from app.core.projects.repository import get_personal_project_id
    from app.core.security.secrets import encrypt_secret
    from app.db.models import GitHubAppInstall, GitHubWebhookConfig

    async def seed() -> uuid.UUID:
        async with db_session_factory() as session:
            user = await session.get(User, seeded_user.id)
            assert user is not None
            project_id = await get_personal_project_id(session, user)
            session.add(
                GitHubAppInstall(
                    app_id="123",
                    private_key_encrypted=encrypt_secret(_rsa_pem()),
                    webhook_secret_encrypted=encrypt_secret("hook-secret"),
                )
            )
            session.add(
                GitHubWebhookConfig(
                    project_id=project_id, repo_full_name="org/repo", enabled=True,
                    branch_filters=[], preview_enabled=False, preview_ttl_seconds=3600,
                )
            )
            await session.commit()
            return project_id

    project_id = asyncio.run(seed())
    _patch_github_api(monkeypatch)

    link = api_client.put(
        f"/api/projects/{project_id}/github-webhook/installation",
        json={"installation_id": "987"},
    )
    assert link.status_code == 403
    assert "GitHub account" in link.json()["detail"]


def _put_claim_update(client, project_id):
    return client.put(
        f"/api/projects/{project_id}/github-webhook",
        json={
            "repo_full_name": "org/new",
            "enabled": True,
            "installation_id": "222",
        },
    )


def _assert_claim_preserved(client, db_session_factory, project_id) -> None:
    import asyncio

    from app.db.models import GitHubAppInstallationId

    stored = client.get(f"/api/projects/{project_id}/github-webhook").json()
    assert stored["repo_full_name"] == "Org/Old"
    assert stored["enabled"] is True
    assert stored["installation_id"] == "111"

    async def mapping_installation() -> str:
        async with db_session_factory() as session:
            row = (
                await session.execute(
                    select(GitHubAppInstallationId).where(
                        GitHubAppInstallationId.project_id == project_id
                    )
                )
            ).scalar_one()
            return row.installation_id

    assert asyncio.run(mapping_installation()) == "111"


@pytest.mark.parametrize("status", [401, 403, 404, 422])
def test_admin_claim_checks_installation_and_rejects_definitive_status(
    api_client, db_session_factory, provision_user, monkeypatch, status: int
) -> None:
    admin_user, admin_token = provision_user(
        "admin-definitive-claim@example.com", role="admin"
    )
    project_id = _seed_linked_webhook_claim(db_session_factory, admin_user)
    _patch_github_api(monkeypatch, installation_repo_status=status)

    with TestClient(api_client.app) as client:
        client.headers["Authorization"] = f"Bearer {admin_token}"
        response = _put_claim_update(client, project_id)
        assert response.status_code == 403
        assert "org/new" in response.json()["detail"]
        _assert_claim_preserved(client, db_session_factory, project_id)


@pytest.mark.parametrize(
    "github_api_kwargs",
    [
        {"installation_repo_status": 500},
        {"installation_repo_status": 429},
        {
            "installation_repo_status": 403,
            "installation_headers": {"Retry-After": "60"},
        },
        {
            "installation_repo_status": 403,
            "installation_headers": {"X-RateLimit-Remaining": "0"},
        },
        {
            "installation_repo_status": 403,
            "installation_body": {"message": "You have exceeded a secondary rate limit"},
        },
        {"installation_error": httpx.ConnectTimeout("timed out")},
    ],
)
def test_claim_transient_installation_failure_returns_503_and_preserves_state(
    api_client,
    db_session_factory,
    provision_user,
    monkeypatch,
    github_api_kwargs: dict[str, Any],
) -> None:
    admin_user, admin_token = provision_user(
        "admin-transient-claim@example.com", role="admin"
    )
    project_id = _seed_linked_webhook_claim(db_session_factory, admin_user)
    _patch_github_api(monkeypatch, **github_api_kwargs)

    with TestClient(api_client.app) as client:
        client.headers["Authorization"] = f"Bearer {admin_token}"
        response = _put_claim_update(client, project_id)
        assert response.status_code == 503
        assert "retry shortly" in response.json()["detail"].lower()
        _assert_claim_preserved(client, db_session_factory, project_id)


@pytest.mark.parametrize(
    ("github_api_kwargs", "expected_status"),
    [
        ({"mint_status": 422}, 403),
        ({"mint_status": 429}, 503),
        ({"mint_status": 500}, 503),
        ({"mint_error": httpx.ConnectTimeout("timed out")}, 503),
    ],
)
def test_claim_token_mint_failure_is_classified_and_preserves_state(
    api_client,
    db_session_factory,
    provision_user,
    monkeypatch,
    github_api_kwargs: dict[str, Any],
    expected_status: int,
) -> None:
    admin_user, admin_token = provision_user(
        "admin-mint-claim@example.com", role="admin"
    )
    project_id = _seed_linked_webhook_claim(db_session_factory, admin_user)
    _patch_github_api(monkeypatch, **github_api_kwargs)

    with TestClient(api_client.app) as client:
        client.headers["Authorization"] = f"Bearer {admin_token}"
        response = _put_claim_update(client, project_id)
        assert response.status_code == expected_status
        detail = response.json()["detail"].lower()
        if expected_status == 403:
            assert "installation" in detail
            assert "org/new" in detail
        else:
            assert "retry shortly" in detail
        _assert_claim_preserved(client, db_session_factory, project_id)


def test_webhook_claim_rejects_claimer_403_without_rate_limit_signal(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    project_id = _seed_app_install(db_session_factory, seeded_user)
    _link_github_identity(db_session_factory, seeded_user.id)
    _patch_github_api(
        monkeypatch,
        user_repo_status=403,
        user_body={"message": "Resource not accessible by integration"},
    )
    put = api_client.put(
        f"/api/projects/{project_id}/github-webhook",
        json={
            "repo_full_name": "org/repo",
            "enabled": True,
            "installation_id": "987",
        },
    )
    assert put.status_code == 403
    assert "cannot access" in put.json()["detail"].lower()
    stored = api_client.get(f"/api/projects/{project_id}/github-webhook").json()
    assert stored["repo_full_name"] is None
    assert stored["installation_id"] is None


def test_claimer_rate_limit_returns_503_and_preserves_state(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    project_id = _seed_linked_webhook_claim(db_session_factory, seeded_user)
    _link_github_identity(db_session_factory, seeded_user.id)
    _patch_github_api(
        monkeypatch,
        user_repo_status=403,
        user_headers={"Retry-After": "30"},
    )
    response = _put_claim_update(api_client, project_id)
    assert response.status_code == 503
    assert "retry shortly" in response.json()["detail"].lower()
    _assert_claim_preserved(api_client, db_session_factory, project_id)


def test_non_admin_claim_update_requires_github_identity(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    project_id = _seed_linked_webhook_claim(db_session_factory, seeded_user)
    _patch_github_api(monkeypatch)
    response = _put_claim_update(api_client, project_id)
    assert response.status_code == 403
    assert "github account" in response.json()["detail"].lower()
    _assert_claim_preserved(api_client, db_session_factory, project_id)


def test_webhook_fresh_mint_failure_returns_retryable_503_without_delivery(
    api_client, db_session_factory, monkeypatch
) -> None:
    import asyncio

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from app.core import github_app
    from app.core.security.secrets import encrypt_secret
    from app.db.models import (
        GitHubAppInstall,
        GitHubAppInstallationId,
        GitHubWebhookConfig,
    )

    project_id = uuid.uuid4()
    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")

    async def seed() -> None:
        async with db_session_factory() as session:
            install = GitHubAppInstall(
                app_id="12345",
                private_key_encrypted=encrypt_secret(pem),
                webhook_secret_encrypted=encrypt_secret("hook-secret"),
            )
            session.add(install)
            await session.flush()
            session.add(
                GitHubAppInstallationId(
                    app_install_id=install.id,
                    project_id=project_id,
                    installation_id="987",
                )
            )
            session.add(
                GitHubWebhookConfig(
                    project_id=project_id,
                    repo_full_name="org/repo",
                    enabled=True,
                    branch_filters=[],
                    preview_enabled=False,
                    preview_ttl_seconds=3600,
                )
            )
            await session.commit()

    asyncio.run(seed())
    state = {"fail": False}
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if state["fail"]:
            raise httpx.ConnectError("GitHub unavailable")
        return httpx.Response(201, json={"token": "ghs_fresh"})

    original = httpx.AsyncClient

    def patched_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return original(*args, **kwargs)

    monkeypatch.setattr(github_app.httpx, "AsyncClient", patched_client)

    async def mint_once() -> str:
        async with db_session_factory() as session:
            return await github_app.installation_token(session, project_id)

    assert asyncio.run(mint_once()) == "ghs_fresh"
    assert len(requests) == 1

    payload = {
        "installation": {"id": 987},
        "repository": {
            "full_name": "org/repo",
            "clone_url": "https://github.com/org/repo.git",
        },
        "ref": "refs/heads/main",
        "after": "abc123def456",
    }
    body = json.dumps(payload, separators=(",", ":")).encode()
    headers = _headers(payload, "hook-secret", "d-fresh-mint-retry", event="push")

    state["fail"] = True
    failed = api_client.post("/webhooks/github", content=body, headers=headers)
    assert failed.status_code == 503
    assert failed.json()["status"] == "failed"
    assert len(requests) == 2
    assert _landed_deliveries(db_session_factory, ["d-fresh-mint-retry"]) == []

    state["fail"] = False
    retried = api_client.post("/webhooks/github", content=body, headers=headers)
    assert retried.status_code == 200
    assert retried.json()["status"] == "received"
    assert len(requests) == 3
    assert len(_landed_deliveries(db_session_factory, ["d-fresh-mint-retry"])) == 1


def test_webhook_mapping_race_returns_503_without_touching_preview(
    api_client, db_session_factory, seeded_user, monkeypatch
) -> None:
    """A resolve→mint mapping race must stay retryable: no consumed delivery,
    no failed marker on the healthy preview."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    from app.core.exceptions import GitHubAppNotConfiguredError
    from app.core.security.secrets import encrypt_secret
    from app.db.models import (
        GitHubAppInstall,
        GitHubAppInstallationId,
        GitHubWebhookConfig,
        GitHubWebhookDelivery,
        PreviewDeploy,
    )

    project_id = uuid.uuid4()

    async def seed() -> None:
        async with db_session_factory() as session:
            install = GitHubAppInstall(
                app_id="123",
                private_key_encrypted=encrypt_secret("pem"),
                webhook_secret_encrypted=encrypt_secret("hook-secret"),
            )
            session.add(install)
            await session.flush()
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
                    branch_filters=[], preview_enabled=True, preview_ttl_seconds=3600,
                    created_by_user_id=seeded_user.id,
                )
            )
            session.add(
                PreviewDeploy(
                    project_id=project_id, repo_full_name="org/repo", pr_number=7,
                    head_sha="aaaabbbbcccc", container_id="healthy-container",
                    container_name="pr-7-healthy", route_host="pr7.example.test",
                    public_url="https://pr7.example.test/",
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                    status="deployed",
                )
            )
            await session.commit()

    asyncio.run(seed())

    async def racing_token(session, project_id, **kwargs) -> str:
        # The mapping vanished between resolve and mint (relink race).
        raise GitHubAppNotConfiguredError("No GitHub App installation is linked")

    monkeypatch.setattr("app.api.routes.webhooks.installation_token", racing_token)

    payload = {
        "action": "opened",
        "installation": {"id": 987},
        "repository": {"full_name": "org/repo"},
        "pull_request": {
            "number": 7,
            "head": {
                "sha": "aaaabbbbcccc",
                "repo": {"fork": False, "clone_url": "https://github.com/org/repo.git"},
            },
        },
    }
    response = api_client.post(
        "/webhooks/github",
        content=json.dumps(payload, separators=(",", ":")).encode(),
        headers=_headers(payload, "hook-secret", "pr-mapping-race", event="pull_request"),
    )
    assert response.status_code == 503
    assert response.json() == {"status": "failed", "detail": "GitHub token unavailable"}

    async def state() -> tuple[int, str, object]:
        async with db_session_factory() as session:
            deliveries = (
                await session.execute(
                    select(GitHubWebhookDelivery).where(
                        GitHubWebhookDelivery.delivery_id == "pr-mapping-race"
                    )
                )
            ).scalars().all()
            row = (
                await session.execute(
                    select(PreviewDeploy).where(PreviewDeploy.pr_number == 7)
                )
            ).scalar_one()
            return len(deliveries), row.status, row.closed_at

    delivery_count, preview_status, closed_at = asyncio.run(state())
    assert delivery_count == 0  # the delivery stays unconsumed for redelivery
    assert preview_status == "deployed"  # the healthy preview is untouched
    assert closed_at is None


def test_delivery_receipt_survives_project_delete_and_keeps_global_dedup(
    db_session_factory,
) -> None:
    import asyncio

    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    from app.db.models import (
        GitHubWebhookDelivery,
        Organization,
        Project,
    )

    async def run() -> tuple[object, int]:
        async with db_session_factory() as session:
            await session.execute(text("PRAGMA foreign_keys=ON"))
            organization = Organization(name="org-history")
            session.add(organization)
            await session.flush()
            project = Project(organization_id=organization.id, name="solo")
            session.add(project)
            await session.flush()
            receipt = GitHubWebhookDelivery(
                delivery_id="survives-delete",
                project_id=project.id,
                repo_full_name="org/repo",
                event="pull_request",
                action="closed",
                pr_number=21,
                status="closed",
            )
            session.add(receipt)
            await session.commit()
            project_id = project.id

        async with db_session_factory() as session:
            stored_project = await session.get(Project, project_id)
            assert stored_project is not None
            await session.delete(stored_project)
            await session.commit()

        async with db_session_factory() as session:
            receipt = (
                await session.execute(
                    select(GitHubWebhookDelivery).where(
                        GitHubWebhookDelivery.delivery_id == "survives-delete"
                    )
                )
            ).scalar_one()
            deleted_project_id = receipt.project_id
            duplicate = GitHubWebhookDelivery(
                delivery_id="survives-delete",
                project_id=None,
                repo_full_name="org/repo",
                event="pull_request",
                action="closed",
                pr_number=21,
                status="closed",
            )
            session.add(duplicate)
            with pytest.raises(IntegrityError):
                await session.commit()
            await session.rollback()
            count = len(
                (
                    await session.execute(
                        select(GitHubWebhookDelivery).where(
                            GitHubWebhookDelivery.delivery_id == "survives-delete"
                        )
                    )
                )
                .scalars()
                .all()
            )
            return deleted_project_id, count

    deleted_project_id, count = asyncio.run(run())
    assert deleted_project_id is None
    assert count == 1


def test_project_delivery_list_hides_null_project_receipt(
    api_client: TestClient, db_session_factory, seeded_user
) -> None:
    import asyncio

    from app.core.projects.repository import get_personal_project_id
    from app.db.models import GitHubWebhookDelivery

    async def project_id() -> uuid.UUID:
        async with db_session_factory() as session:
            user = await session.get(User, seeded_user.id)
            assert user is not None
            return await get_personal_project_id(session, user)

    project_id_value = asyncio.run(project_id())

    async def seed() -> None:
        async with db_session_factory() as session:
            session.add(
                GitHubWebhookDelivery(
                    delivery_id="d-project-receipt",
                    project_id=project_id_value,
                    repo_full_name="org/repo",
                    event="push",
                    status="received",
                )
            )
            session.add(
                GitHubWebhookDelivery(
                    delivery_id="d-null-receipt",
                    project_id=None,
                    repo_full_name="org/repo",
                    event="pull_request",
                    action="closed",
                    status="closed",
                )
            )
            await session.commit()

    asyncio.run(seed())
    entries = api_client.get(
        f"/api/projects/{project_id_value}/github-webhook/deliveries"
    ).json()
    assert [entry["delivery_id"] for entry in entries] == ["d-project-receipt"]


def test_duplicate_delivery_rollback_leaves_pending_previews_untouched(
    db_session_factory,
) -> None:
    import asyncio
    from datetime import UTC, datetime

    from app.api.routes.webhooks import _commit_delivery_once
    from app.db.models import GitHubWebhookDelivery, PreviewDeploy

    project_id = uuid.uuid4()

    async def run() -> tuple[str, object, int]:
        async with db_session_factory() as session:
            preview = PreviewDeploy(
                project_id=project_id,
                repo_full_name="org/repo",
                pr_number=31,
                head_sha="abc",
                expires_at=datetime.now(UTC),
                status="deployed",
            )
            existing = GitHubWebhookDelivery(
                delivery_id="dup-race-close",
                project_id=project_id,
                repo_full_name="org/repo",
                event="pull_request",
                action="closed",
                pr_number=31,
                status="closed",
            )
            session.add_all([preview, existing])
            await session.commit()
            preview_id = preview.id

        async with db_session_factory() as session:
            row = await session.get(PreviewDeploy, preview_id)
            assert row is not None
            row.status = "close_pending"
            row.closed_at = None
            duplicate = GitHubWebhookDelivery(
                delivery_id="dup-race-close",
                project_id=project_id,
                repo_full_name="org/repo",
                event="pull_request",
                action="closed",
                pr_number=31,
                status="close_pending",
            )
            session.add(duplicate)
            assert await _commit_delivery_once(session, duplicate) is False

        async with db_session_factory() as session:
            row = await session.get(PreviewDeploy, preview_id)
            assert row is not None
            receipts = (
                await session.execute(
                    select(GitHubWebhookDelivery).where(
                        GitHubWebhookDelivery.delivery_id == "dup-race-close"
                    )
                )
            ).scalars().all()
            return row.status, row.closed_at, len(receipts)

    assert asyncio.run(run()) == ("deployed", None, 1)


def test_commit_delivery_propagates_unrelated_integrity_error(
    db_session_factory,
) -> None:
    import asyncio

    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    from app.api.routes.webhooks import _commit_delivery_once
    from app.db.models import GitHubWebhookDelivery

    async def run() -> None:
        async with db_session_factory() as session:
            await session.execute(text("PRAGMA foreign_keys=ON"))
            broken = GitHubWebhookDelivery(
                delivery_id="fk-broken-delivery",
                project_id=uuid.uuid4(),
                repo_full_name="org/repo",
                event="pull_request",
                action="closed",
                status="close_pending",
            )
            session.add(broken)
            with pytest.raises(IntegrityError):
                await _commit_delivery_once(session, broken)

    asyncio.run(run())
