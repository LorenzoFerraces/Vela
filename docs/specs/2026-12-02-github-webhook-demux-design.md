# GitHub webhook demultiplexing design

- Date: 2026-12-02
- Status: implemented
- Scope: `feat/full-platform-features` worktree (`C:\Users\lolo\.local\share\opencode\worktree\ab1b01\full-platform-features`)

## Context

Each institution deploys its own Vela instance. The current receiver is
`POST /webhooks/github/{project_id}` in `backend/app/api/routes/webhooks.py:72`.
A GitHub App has exactly one webhook URL, so with the project ID in the path one
App can only serve one project. The fix is to make the receiver projectless and
resolve the target from the delivery payload, the way multi-tenant hosts do:
GitHub delivers to one URL, the receiver demultiplexes by installation and repo.

The instance-wide singleton `GitHubAppInstall` (`backend/app/db/models.py:768-777`)
is unchanged. Each institution keeps its own App ID, PEM and webhook secret in
its own database, encrypted with `VELA_TOKEN_ENCRYPTION_KEY`.

## Decisions

1. Replace `/webhooks/github/{project_id}` outright with `/webhooks/github`.
   No compatibility alias; institutions reconfigure their App webhook URL in
   the same rollout window.
2. Resolve the project from `installation.id` via `GitHubAppInstallationId`,
   then verify `repository.full_name` against that project's
   `GitHubWebhookConfig`. Because one installation serves many projects,
   exactly one config must match `(installation, repo)`; zero or several
   matches are ignored. Legacy payloads without an `installation` object fall
   back to a unique match on `repo_full_name` only through a mapping linked to
   the current App; unlinked staged configs never route. Repository names are
   normalized on write and compared case-insensitively.
3. Always mint installation tokens fresh on each call, keyed by the resolved
   installation ID. No process-local cache and no expiry skew.
4. No database migration.

## Non-goals

- Multiple GitHub Apps per instance; `GitHubAppInstall` stays a singleton.
- A shared platform-owned GitHub App or cross-instance webhook router.
- Replay/redelivery of stored deliveries (existing dedup behaviour stays).
- Polling fallback for instances without public ingress.

## Detailed design

### 1. Receiver ÔÇö `backend/app/api/routes/webhooks.py`

Replace the decorator at L72 with `@router.post("/webhooks/github")` and remove
`project_id: uuid.UUID` from the `github_webhook` signature. Helper signatures
keep their `project_id` argument; the resolved value is passed through them:
`_fail_existing_preview` (L203), `_enqueue_preview` (L224), `_run_preview_worker`
(L350), `_enqueue_push_deploy` (L396), `_run_push_deploy_worker` (L473),
`_teardown_preview_row` (L508), quota gates (L293-296, L424-428),
`RunFromSourceRequest` (L319, L442), `registry.create` (L321-327, L444-450).

New handler order:

1. Read raw body and `X-GitHub-Delivery`, `X-Hub-Signature-256`,
   `X-GitHub-Event` (unchanged L87-90).
2. Load global `GitHubAppInstall` and verify HMAC with its decrypted webhook
   secret (unchanged L91-97).
3. Validate `X-GitHub-Hook-Installation-Target-Type` and
   `X-GitHub-Hook-Installation-Target-ID`. Missing headers are tolerated
   (older deliveries omit them); a present pair that does not equal
   `("integration", install.app_id)` is rejected with 400.
4. Parse JSON with `.get()` for every field. L114 and L129 currently index
   `body["repository"]["full_name"]` directly and would raise on `ping` or
   installation events.
5. Resolve project:
   - `installation_id = str(body.get("installation", {}).get("id") or "")`
   - Join `GitHubAppInstallationId` (`app_install_id == install.id`,
     `installation_id`) to `GitHubWebhookConfig` on `project_id`, requiring
     `repo_full_name == body.get("repository", {}).get("full_name")` and
     `enabled=True`. Exactly one row resolves the project; zero or several
     mean `{"status":"ignored"}`.
   - Without an `installation` object, resolve a legacy delivery by a unique
     enabled `repo_full_name` match through a mapping for the current App;
     ambiguous, unlinked, or missing means ignored.
6. Dedup by `X-GitHub-Delivery` against `GitHubWebhookDelivery.delivery_id`.
   This moves after resolution because the delivery row has a NOT NULL
   `project_id` FK (L161-179). Existing hit returns `{"status":"duplicate"}`.
7. Mint the installation token through the fresh exchange below. Preserve the
   current behaviour of failing with 503 *before* inserting the delivery row
   (L140-159) so GitHub retries transient token-mint failures.
8. Insert the delivery and dispatch as today (L181-200): preview enqueue, PR
   close teardown, push deploy, otherwise `{"status":"received"}`.

The app config APIs (L531-695) and the router inclusion at
`backend/app/api/app.py:356` are unchanged. The receiver stays outside `/api`
because HMAC is its only authentication.

### 2. Fresh installation tokens — `backend/app/core/github_app.py`

Keep `installation_token(session: AsyncSession, project_id: uuid.UUID, *,
installation_id: str | None = None) -> str` with both callers —
`webhooks.py` and `backend/app/core/deploy/github_auth.py` — minting fresh.

On every call:

- Resolve the installation through the existing `GitHubAppInstallationId`
  lookup, optionally bounded by `installation_id`.
- Build a fresh App JWT and POST it to GitHub's access-tokens endpoint.
- Return GitHub's access token without storing it in process memory.

No cache, no expiry skew, no lock, and no test-only cache clearing helper.
Token contents are short-lived and never logged.

### 3. Companion changes

- **Installation ID entry is blocking.** `PUT /api/projects/{project_id}/github-webhook/installation`
  exists (`webhooks.py:639-674`) but no frontend caller exists in
  `frontend/src/api/githubApp.ts` or `frontend/src`. One App serving many
  projects requires recording the installation ID per project; add a field to
  the project webhook settings form and wire that endpoint.
- **Docs:** update `docs/specs/2026-11-20-platform-features-design.md:118-125`
  ("per-project webhook endpoint") and the affected lines in
  `docs/plans/2026-11-22-group-c-deploy-lifecycle.md`. Add the missing
  operator-facing line: set the GitHub App Payload URL to
  `https://<instance-host>/webhooks/github`.
- No schema change and no Alembic migration.

### 4. Tests

- Update all project-id URLs in `backend/tests/test_webhooks.py` (L44, 69,
  105, 114, 155, 358, 431, 494, 673) and `backend/tests/test_previews.py`
  (L182, 223, 387, 501, 527, 545, 703, 752, 807).
- Update the OpenAPI assertion at `test_webhooks.py:303-306` to the new path.
- Add cases: resolves project by installation ID + repo; unknown installation
  or repo returns ignored; wrong installation-target headers return 400;
  missing `installation`/`repository` fields do not 500; every call mints a
  fresh installation token; dedup still returns duplicate.
- Frontend E2E specs post to config APIs only (`teams.spec.ts`,
  `previews.spec.ts`), so no receiver URL changes are needed there.

## Error handling

| Situation | Response |
|---|---|
| Bad/missing signature | 400 |
| Wrong installation-target headers | 400 |
| Unknown installation or repo | 200 `{"status":"ignored"}` |
| Duplicate delivery ID | 200 `{"status":"duplicate"}` |
| Token mint failure | 503 before delivery row is written, so GitHub retries |
| Internal errors | Safe generic message; no stack traces or internals in the body |

## Rollout

No alias: the old path is gone in the same deploy as the new one. Each
institution must edit its GitHub App webhook URL to
`https://<instance-host>/webhooks/github` inside that window. Until it does,
GitHub deliveries to the old path 404 and are not processed. Announce the
window to operators; do not attempt automatic migration of App settings.

## Risks / open items

- GitHub App target headers are sent on App-level webhook deliveries, but a
  delivery without them is accepted rather than rejected; only a present
  mismatching pair returns 400.
- Installation IDs must be entered per project in the UI before the first
  delivery arrives; otherwise deliveries are ignored. Consider a follow-up
  to surface that state in the settings card.
- Fork PRs still use raw `head.sha` + `head.repo.clone_url` and are broken;
  tracked separately in the QA bug report, not fixed by this change.
