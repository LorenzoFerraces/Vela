# PR #41 Webhook and Preview Fixes

Status: approved, revised 2026-12-24.

## Proxy
Add an exact `location = /webhooks/github` in `frontend/nginx.conf`, rejecting non-POST requests with 405 and proxying POSTs to `http://api:8000` without a URI rewrite so the method, path, headers, and body reach FastAPI intact. Existing `/api/` proxying is unchanged. Extend `infra-smoke` to POST an unsigned delivery through nginx and assert HTTP 503 `{"detail":"GitHub App is not configured"}`; also assert a GET is rejected rather than served by the SPA.

## Routing and claims
Normalize repository names with `strip().lower()` on writes and compare existing stored values case-insensitively (`lower(trim(column))`) so mixed-case configs, conflicts, and previews match without migrating data. Staged configs (enabled but unlinked) remain saveable but are excluded from all routing, including legacy payloads that omit an installation object; a legacy match must have a linked installation mapping for the current App.

Require every enabled linked claim, whether saved through the config or installation-link endpoint, to verify installation access using a freshly minted installation token and, for non-admins, the claimer's linked GitHub identity access. Preserve only the admin exemption from the claimer identity/access check; admins still require installation verification.

Classify GitHub verification results as follows:
- Allow only HTTP 200 for repository access.
- Reject with 403 and preserve prior config/mapping state on definitive access or credential failures: non-rate-limit 403, 401, 404, other 4xx, invalid 4xx token-mint requests, and a missing claimer identity.
- Treat transient failures as 503 with prior state preserved: 429, 403 rate-limit responses signaled by `Retry-After`, `X-RateLimit-Remaining: 0`, or a rate-limit/abuse-detection message, 5xx responses, network errors, and timeouts. An unreachable or unmintable token must not silently skip verification.

Always mint installation tokens fresh: remove the process-local token cache and `force_refresh` parameter so every mint performs the GitHub exchange.

## Signed PR close cleanup
For every signed `pull_request.closed` delivery, after HMAC and target validation:

1. Dedup by `delivery_id` before any side effects; an existing receipt returns `duplicate` and does nothing.
2. Resolve the project config read-only and query open previews across all projects by normalized repository and PR number, including after relinks or reassignment. Attribute the receipt to one real project deterministically: the first matching preview's project (ordered by `created_at`, `id`), otherwise the resolved project, otherwise `NULL`; never invent a project.
3. Atomically commit the `GitHubWebhookDelivery` receipt with status `close_pending` and mark the matched preview rows `status = "close_pending"` (`closed_at` null) in the same transaction, before calling the orchestrator or traffic router. A racing duplicate insert rolls back both the receipt and the pending marks and returns `duplicate`; unrelated `IntegrityError`s after rollback propagate. A duplicate close does no side effects.
4. After the commit, re-lock the matched rows that are still `close_pending` and remove their containers and routes. Removal is idempotent: container-not-found and route-not-found count as success. A preview becomes `closed` with `closed_at` set only after both removals succeed; any failure leaves `closed_at` null, sets status `close_pending`, and records the error. The receipt becomes `closed` only after every matched preview is terminal; otherwise it remains `close_pending` with an error. Re-locking the still-pending rows keeps a reopened preview from being overwritten by the older close. Return `received` when the close is accepted and cleaned, `failed` (HTTP 200) when cleanup remains pending for GC, and `ignored` only when no project resolved, no preview matched, and the retained receipt is terminal.

Keep receipts independently of projects with a small Alembic migration `0028_webhook_delivery_null` (revising `0027_group_c_lifecycle`): make `GitHubWebhookDelivery.project_id` nullable with `ON DELETE SET NULL` while retaining the existing global unique constraint on `delivery_id`. Existing receipts remain attributed to their projects; upgrade does not rewrite rows. Downgrade deletes receipts whose project is `NULL` before restoring `NOT NULL` and `ON DELETE CASCADE`. Consumers keep working: delivery listing filters by project and therefore hides orphaned receipts, the push worker addresses receipts by primary key, and the public response schema is unchanged.

The existing 60-second preview GC loop also selects previews whose TTL has passed or whose status is `close_pending` regardless of TTL, retries idempotent removal, and marks them terminal only after success. Terminal status is `closed` for close-pending rows and `expired` for TTL-only rows; failed removals remain `close_pending` with null `closed_at`. GC finalizes each pending close receipt only when no matching normalized-repository/PR preview remains `close_pending`. A preview reopened after a failed close is reset to its new non-`close_pending` status, so GC never closes the reopened preview from the older receipt and can finalize that receipt. A receipt whose project was deleted remains and is finalized even when there are no preview rows. Preview rows still cascade with project deletion, so resources belonging to already-deleted preview rows cannot be discovered from a retained receipt; cross-project preview cleanup covers rows that remain. Manual preview revoke uses the same teardown helper, leaving failed removals `close_pending` for GC.

## Tests
Add API and unit tests for staged/unlinked resolution, each claim outcome with prior state preservation, always-fresh mints, normalized writes and case-insensitive routing/conflicts/previews, atomic receipt-before-side-effect ordering, duplicate and unresolved/cross-project closes, deterministic receipt attribution, project-deletion `SET NULL` receipt retention and downgrade-safe migration behavior, and retryable failed teardown/GC including not-found idempotency. The Compose smoke asserts the proxied webhook response and POST-only behavior.
