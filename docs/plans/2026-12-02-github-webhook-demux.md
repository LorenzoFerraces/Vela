# GitHub Webhook Demux Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the project-ID-in-path GitHub webhook receiver with one projectless endpoint that resolves the owning project from the delivery payload, so one GitHub App per self-hosted Vela instance can serve many projects and repos.

**Architecture:** The receiver stays outside `/api` and keeps HMAC as its only authentication. After signature verification it resolves a `GitHubWebhookConfig` from `installation.id` (via `GitHubAppInstallationId`) plus `repository.full_name`, then runs the unchanged deploy/preview dispatch with the resolved `project_id`. Installation tokens are cached in-process keyed by installation ID. No schema change.

**Tech Stack:** FastAPI, SQLAlchemy async, pytest, PyJWT, httpx; React 19 + Vite 8 + TypeScript, Playwright.

## Global Constraints

- Implementation branch: create `fix/github-webhook-demux` from `origin/fix/qa-followups`. Do **not** base on `origin/dev` (`db128ab`): it contains none of the GitHub App code.
- No Alembic migration, no new Python or npm dependency.
- Exact npm versions already in `package.json`; `frontend/.npmrc` sets `save-exact=true`.
- Backend tests: from `backend/`, run `python -m pytest tests -q` with `VELA_FAKE_ORCHESTRATOR=1` and `VELA_DATABASE_URL=sqlite+aiosqlite:///:memory:`.
- Frontend: `npm run typecheck`, `npm run lint`, `npm run build`, `npm run test:e2e` from `frontend/`.
- Follow `AGENTS.md`: short labels, visible `<label htmlFor>`, no raw hex in components, concise docs, both test suites after substantive changes, docker compose check before completion.
- Never return stack traces or internal identifiers in user-facing errors.
- The receiver remains mounted without an `/api` prefix (`backend/app/api/app.py:356`).

---

### Task 0: Create the implementation branch and carry the design docs over

**Files:**
- Create: worktree at `.worktrees/fix/github-webhook-demux` (or user-preferred worktree root)
- Modify: none

**Interfaces:**
- Consumes: none
- Produces: a clean worktree on branch `fix/github-webhook-demux` based on `origin/fix/qa-followups`, with the spec and this plan committed at `docs/specs/2026-12-02-github-webhook-demux-design.md` and `docs/plans/2026-12-02-github-webhook-demux.md`.

- [ ] **Step 1: Verify the base contains the GitHub App code**

Run from the main checkout:

```powershell
git ls-tree -r --name-only origin/fix/qa-followups | Select-String 'github_app.py|routes/webhooks.py|previews.py'
```

Expected: all four paths listed. If not, stop ÔÇö wrong base.

- [ ] **Step 2: Confirm worktree consent, then create the isolated workspace**

Ask the user before creating a worktree unless they already declared a preference. After consent:

```powershell
git worktree add .worktrees/fix/github-webhook-demux -b fix/github-webhook-demux origin/fix/qa-followups
```

If `.worktrees` is not gitignored, add it to `.gitignore` on the current branch and commit before this step.

- [ ] **Step 3: Carry the two design docs from the feature worktree**

Run inside the new worktree (both worktrees share the object database):

```powershell
git show feat/full-platform-features:docs/specs/2026-12-02-github-webhook-demux-design.md | Set-Content -Encoding utf8 docs/specs/2026-12-02-github-webhook-demux-design.md
git show feat/full-platform-features:docs/plans/2026-12-02-github-webhook-demux.md | Set-Content -Encoding utf8 docs/plans/2026-12-02-github-webhook-demux.md
git add docs/specs/2026-12-02-github-webhook-demux-design.md docs/plans/2026-12-02-github-webhook-demux.md
git commit -m "docs: carry webhook demux spec and plan onto implementation branch"
```

- [ ] **Step 4: Verify clean baseline**

```powershell
$env:VELA_FAKE_ORCHESTRATOR = "1"
$env:VELA_DATABASE_URL = "sqlite+aiosqlite:///:memory:"
python -m pytest tests -q
```

Expected: all tests pass. Report failures before continuing.

---

### Task 1: GitHub App target validation and token cache

**Files:**
- Modify: `backend/app/core/github_app.py`
- Test: `backend/tests/test_github_app.py`

**Interfaces:**
- Consumes: `installation_token(session, project_id) -> str` (existing)
- Produces: `verify_installation_target(target_type: str | None, target_id: str | None, app_id: str) -> bool`, `_clear_token_cache() -> None`, and a cached `installation_token` with the same signature and exceptions.

- [ ] **Step 1: Write failing tests**

Append to `backend/tests/test_github_app.py`:

```python
@pytest.fixture(autouse=True)
def _clear_installation_token_cache() -> None:
    github_app._clear_token_cache()


def test_verify_installation_target_accepts_only_matching_app() -> None:
    assert github_app.verify_installation_target("integration", "12345", "12345") is True
    assert github_app.verify_installation_target("integration", "999", "12345") is False
    assert github_app.verify_installation_target("repository", "12345", "12345") is False
    # Older deliveries omit the headers; they are not a mismatch.
    assert github_app.verify_installation_target(None, None, "12345") is True


def test_installation_token_is_cached_until_expiry(
    db_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = uuid.uuid4()
    pem = _rsa_pem()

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
            await session.commit()

    asyncio.run(seed())
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            201,
            json={"token": "ghs_cached", "expires_at": "2099-01-01T00:00:00Z"},
        )

    original = httpx.AsyncClient

    def patched_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return original(*args, **kwargs)

    monkeypatch.setattr(github_app.httpx, "AsyncClient", patched_client)

    async def call() -> str:
        async with db_session_factory() as session:
            return await github_app.installation_token(session, project_id)

    assert asyncio.run(call()) == "ghs_cached"
    assert asyncio.run(call()) == "ghs_cached"
    assert len(requests) == 1

    github_app._clear_token_cache()
    assert asyncio.run(call()) == "ghs_cached"
    assert len(requests) == 2
```

- [ ] **Step 2: Run to verify failure**

```powershell
python -m pytest tests/test_github_app.py -q
```

Expected: FAIL with `AttributeError: module 'app.core.github_app' has no attribute '_clear_token_cache'`.

- [ ] **Step 3: Implement the helpers and caching**

In `backend/app/core/github_app.py`, add `from datetime import datetime` to the imports, then add:

```python
_TOKEN_CACHE: dict[str, tuple[str, float]] = {}


def _clear_token_cache() -> None:
    """Drop cached installation tokens (tests and credential rotation)."""
    _TOKEN_CACHE.clear()


def verify_installation_target(
    target_type: str | None, target_id: str | None, app_id: str
) -> bool:
    """Reject App-level deliveries aimed at a different GitHub App.

    Missing headers are tolerated: they are not a mismatch, and older
    deliveries do not send them.
    """
    if target_type is None and target_id is None:
        return True
    return target_type == "integration" and target_id == app_id
```

Replace the body of `installation_token` from the `mapping` lookup onward with:

```python
    mapping = (
        await session.execute(
            select(GitHubAppInstallationId).where(
                GitHubAppInstallationId.project_id == project_id
            )
        )
    ).scalar_one_or_none()
    if mapping is None:
        raise GitHubAppNotConfiguredError(
            "No GitHub App installation is linked to this project"
        )

    cached = _TOKEN_CACHE.get(mapping.installation_id)
    if cached is not None and cached[1] - 30 > time.time():
        return cached[0]

    now = int(time.time())
    assertion = jwt.encode(
        {"iat": now - 60, "exp": now + 540, "iss": install.app_id},
        decrypt_secret(install.private_key_encrypted),
        algorithm="RS256",
    )
    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"https://api.github.com/app/installations/{mapping.installation_id}/access_tokens",
            headers={
                "Authorization": f"Bearer {assertion}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        response.raise_for_status()
        payload = response.json()
    token = str(payload["token"])
    expires_at = time.time() + 3600
    raw_expiry = payload.get("expires_at")
    if isinstance(raw_expiry, str):
        try:
            expires_at = datetime.fromisoformat(
                raw_expiry.replace("Z", "+00:00")
            ).timestamp()
        except ValueError:
            pass
    # ponytail: per-process dict, no lock; duplicate mints under a burst are harmless.
    _TOKEN_CACHE[mapping.installation_id] = (token, expires_at)
    return token
```

Keep the `install` lookup and `GitHubAppNotConfiguredError` above `mapping` unchanged.

- [ ] **Step 4: Run tests to verify pass**

```powershell
python -m pytest tests/test_github_app.py -q
```

Expected: all tests pass, including the pre-existing `test_installation_token_posts_signed_jwt`.

- [ ] **Step 5: Commit**

```powershell
git add backend/app/core/github_app.py backend/tests/test_github_app.py
git commit -m "feat(github-app): validate installation target and cache tokens"
```

---

### Task 2: Projectless receiver with payload-based resolution

**Files:**
- Modify: `backend/app/api/routes/webhooks.py:1-200`
- Test: `backend/tests/test_webhooks.py`

**Interfaces:**
- Consumes: `verify_installation_target(target_type, target_id, app_id) -> bool` and `installation_token(session, project_id) -> str` from Task 1.
- Produces: `POST /webhooks/github` and `_resolve_webhook_config(session, install, body) -> GitHubWebhookConfig | None`. All existing helper signatures keep their `project_id` argument.

- [ ] **Step 1: Write failing tests**

Replace the `_headers` helper at the top of `backend/tests/test_webhooks.py` with:

```python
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
```

Append these tests (they use `encrypt_secret`, `GitHubAppInstall`, `GitHubAppInstallationId`, `GitHubWebhookConfig`, `GitHubWebhookDelivery` and `select`, already available via local imports or imports added in Step 3):

```python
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
```

Note: these tests use `event="ping"`, which needs no installation token and no deploy worker, so resolution can be verified in isolation.

- [ ] **Step 2: Run to verify failure**

```powershell
python -m pytest tests/test_webhooks.py -q -k "resolves_project or unknown_installation or wrong_installation_target or without_installation"
```

Expected: FAIL with 404 because `/webhooks/github` does not exist.

- [ ] **Step 3: Implement the receiver**

In `backend/app/api/routes/webhooks.py`, update imports:

```python
from typing import Any
from fastapi import HTTPException
from app.core.github_app import (
    installation_token,
    verify_github_signature,
    verify_installation_target,
)
from app.db.models import (
    GitHubAppInstall,
    GitHubAppInstallationId,
    GitHubWebhookConfig,
    GitHubWebhookDelivery,
)
```

(Keep all existing imports; add only the missing names.)

Insert this helper immediately above `github_webhook`:

```python
async def _resolve_webhook_config(
    session: AsyncSession, install: GitHubAppInstall, body: dict[str, Any]
) -> GitHubWebhookConfig | None:
    """Find the enabled project config for this App-level delivery."""
    repo_full_name = str((body.get("repository") or {}).get("full_name") or "")
    if repo_full_name == "":
        return None
    installation_id = str((body.get("installation") or {}).get("id") or "")
    if installation_id:
        mapping = (
            await session.execute(
                select(GitHubAppInstallationId).where(
                    GitHubAppInstallationId.app_install_id == install.id,
                    GitHubAppInstallationId.installation_id == installation_id,
                )
            )
        ).scalar_one_or_none()
        if mapping is None:
            return None
        return (
            await session.execute(
                select(GitHubWebhookConfig).where(
                    GitHubWebhookConfig.project_id == mapping.project_id,
                    GitHubWebhookConfig.repo_full_name == repo_full_name,
                    GitHubWebhookConfig.enabled.is_(True),
                )
            )
        ).scalar_one_or_none()
    # ponytail: legacy payloads without an installation resolve by unique repo.
    rows = (
        await session.execute(
            select(GitHubWebhookConfig).where(
                GitHubWebhookConfig.repo_full_name == repo_full_name,
                GitHubWebhookConfig.enabled.is_(True),
            )
        )
    ).scalars().all()
    return rows[0] if len(rows) == 1 else None
```

Replace the decorator and the first block of `github_webhook` (from the decorator through the old config lookup) with:

```python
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
    config = await _resolve_webhook_config(session, install, body)
    if config is None:
        return {"status": "ignored"}
    project_id = config.project_id
    repo_full_name = config.repo_full_name

    existing = (
        await session.execute(
            select(GitHubWebhookDelivery).where(
                GitHubWebhookDelivery.delivery_id == delivery_id
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return {"status": "duplicate"}
```

Delete the old inline `body["repository"]["full_name"]` config lookup and the old `repo_full_name = body[...]` line from the remaining handler. Everything else ÔÇö ref/branch filters, `pull_request` parsing, token mint, delivery insert, and dispatch ÔÇö stays byte-for-byte the same.

- [ ] **Step 4: Run the new tests**

```powershell
python -m pytest tests/test_webhooks.py -q -k "resolves_project or unknown_installation or wrong_installation_target or without_installation"
```

Expected: all four pass.

- [ ] **Step 5: Migrate existing test URLs mechanically**

Create a throwaway script outside the repo (e.g. `$env:TEMP\rewrite_webhook_urls.py`):

```python
from pathlib import Path
import re

for name in ("backend/tests/test_webhooks.py", "backend/tests/test_previews.py"):
    path = Path(name)
    text = path.read_text()
    text = text.replace('f"/webhooks/github/{project_id}"', '"/webhooks/github"')
    text = re.sub(r"/webhooks/github/[0-9a-fA-F-]{36}", "/webhooks/github", text)
    path.write_text(text)
```

Run it from the worktree root, then update the OpenAPI assertion in `backend/tests/test_webhooks.py`:

```python
def test_webhook_routes_are_outside_api(api_client: TestClient) -> None:
    paths = cast(FastAPI, api_client.app).openapi()["paths"]
    assert "/webhooks/github" in paths
    assert not any(path.startswith("/api/webhooks") for path in paths)
```

Delete the throwaway script.

- [ ] **Step 6: Run both webhook test files**

```powershell
python -m pytest tests/test_webhooks.py tests/test_previews.py -q
```

Expected: all pass. Any failure in a payload that used `body["repository"]` directly indicates a missed line from Step 3 ÔÇö replace it with `config.repo_full_name`.

- [ ] **Step 7: Commit**

```powershell
git add backend/app/api/routes/webhooks.py backend/tests/test_webhooks.py backend/tests/test_previews.py
git commit -m "feat(webhooks): resolve project from installation and repo"
```

---

### Task 3: Wire the per-project installation ID in the UI

**Files:**
- Modify: `frontend/src/api/githubApp.ts`
- Modify: `frontend/src/api/client.ts`
- Modify: `frontend/src/pages/teams/WebhookSettings.tsx`

**Interfaces:**
- Consumes: `PUT /api/projects/{project_id}/github-webhook/installation` (already implemented in `backend/app/api/routes/webhooks.py:639-674`).
- Produces: `setInstallationLink(projectId, body)` and a webhook form that can save an installation ID without clearing an existing one.

- [ ] **Step 1: Write the failing type check**

Add to `frontend/src/pages/teams/WebhookSettings.tsx` imports and usage first:

```tsx
import {
  formatApiError,
  getWebhookConfig,
  listWebhookDeliveries,
  setInstallationLink,
  setWebhookConfig,
  type WebhookDeliveryPublic,
} from '../../api/client'
```

Extend the form state:

```tsx
type FormState = {
  repo: string
  installationId: string
  branchFilters: string
  enabled: boolean
  previewEnabled: boolean
  ttl: string
}

const initialForm: FormState = {
  repo: '',
  installationId: '',
  branchFilters: '',
  enabled: false,
  previewEnabled: false,
  ttl: '3600',
}
```

In `handleSave`, immediately after the existing `await setWebhookConfig(...)` call:

```tsx
      const installationId = form.installationId.trim()
      if (installationId !== '') {
        await setInstallationLink(projectId, { installation_id: installationId })
      }
```

Add the field after the Repository label block in the form:

```tsx
            <label className="teams-page__field teams-page__field--grow">
              Installation ID
              <input
                className="teams-page__input"
                value={form.installationId}
                disabled={busy}
                placeholder="GitHub App installation ID"
                onChange={(event) => update('installationId', event.target.value)}
              />
            </label>
```

Do not load the existing value: the field starts empty, and an empty value skips the PUT so an existing link is never overwritten with an empty string.

- [ ] **Step 2: Run typecheck to verify failure**

```powershell
cd frontend; npm run typecheck
```

Expected: FAIL ÔÇö `setInstallationLink` is not exported.

- [ ] **Step 3: Add the API client function**

In `frontend/src/api/githubApp.ts`, append:

```ts
export interface InstallationLinkPublic {
  project_id: string
  installation_id: string
  account_login: string | null
}

export interface InstallationLinkUpdate {
  installation_id: string
  account_login?: string | null
}

export const setInstallationLink = (
  projectId: string,
  body: InstallationLinkUpdate,
) =>
  apiPut<InstallationLinkPublic, InstallationLinkUpdate>(
    `/api/projects/${projectId}/github-webhook/installation`,
    body,
  )
```

In `frontend/src/api/client.ts`, add `setInstallationLink` to the existing re-export block that starts around line 58 and already exports `getWebhookConfig`, `listWebhookDeliveries`, and `setWebhookConfig`.

- [ ] **Step 4: Verify frontend**

```powershell
npm run typecheck
npm run lint
npm run test:e2e -- e2e/teams.spec.ts e2e/previews.spec.ts
```

Expected: all pass. Stop any dev server on ports 8000/5173 first.

- [ ] **Step 5: Commit**

```powershell
git add frontend/src/api/githubApp.ts frontend/src/api/client.ts frontend/src/pages/teams/WebhookSettings.tsx
git commit -m "feat(ui): let project owners set the GitHub installation ID"
```

---

### Task 4: Docs, full verification and rollout note

**Files:**
- Modify: `docs/specs/2026-11-20-platform-features-design.md:121`
- Modify: `docs/plans/2026-11-22-group-c-deploy-lifecycle.md:687,724,752,825`
- Modify: the dev/QA doc that currently names smee/ngrok (in the main checkout: `docs/plans/manual-testing-plan.md:64`)

**Interfaces:**
- Consumes: all of Tasks 1-3.
- Produces: docs consistent with `POST /webhooks/github`, and a verified branch.

- [ ] **Step 1: Update the design doc**

Replace line 121 of `docs/specs/2026-11-20-platform-features-design.md`:

```markdown
- Single webhook endpoint that verifies the HMAC and resolves the owning project from `installation.id` and `repository.full_name`.
```

- [ ] **Step 2: Update the lifecycle plan references**

In `docs/plans/2026-11-22-group-c-deploy-lifecycle.md`, apply these exact replacements:

```text
line 687:  `POST /webhooks/github/{project_id}` -> `POST /webhooks/github`
line 724:  "/webhooks/github/00000000-0000-0000-0000-000000000001" -> "/webhooks/github"
line 752:  url = f"/webhooks/github/{project_id}" -> url = "/webhooks/github"
line 825:  @router.post("/webhooks/github/{project_id}") -> @router.post("/webhooks/github")
```

Also update the interface text on line 687 to mention `verify_installation_target(target_type, target_id, app_id) -> bool`.

- [ ] **Step 3: Add the operator-facing Payload URL line**

In the QA doc where Phase 5 lists prerequisites, replace the tunnel sentence with the concise production/dev URL rules:

```markdown
Use the GitHub App's Payload URL `https://<instance-host>/webhooks/github`; for local webhook testing, forward a public URL to `http://127.0.0.1:8000/webhooks/github` (smee, ngrok or a tunnel).
```

Keep the readme itself concise; do not duplicate this there.

- [ ] **Step 4: Run the full verification gate**

```powershell
$env:VELA_FAKE_ORCHESTRATOR = "1"
$env:VELA_DATABASE_URL = "sqlite+aiosqlite:///:memory:"
cd backend
python -m pytest tests -q
ruff check .
mypy app/ tests/
cd ../frontend
npm run typecheck
npm run lint
npm run build
npm run test:e2e
cd ..
docker compose -f docker-compose.yml config -q
docker compose up -d --build
docker compose ps
docker compose down
```

Expected: tests/lint/typecheck/build/E2E all pass; `docker compose ps` shows `migrate` completed and `api` healthy before teardown.

- [ ] **Step 5: Commit**

```powershell
git add docs/
git commit -m "docs: update webhook receiver paths and Payload URL guidance"
```

Rollout note for the user: there is no compatibility alias. Every institution must set its GitHub App Payload URL to `https://<their-host>/webhooks/github` in the same deploy window; deliveries to the old path 404 until then.
