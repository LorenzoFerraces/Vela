# PR #41 Webhook and Preview Fixes

## Proxy
Add an exact `location = /webhooks/github` POST-only proxy in `frontend/nginx.conf` to the Compose `api` service, preserving method, path, headers, and body. Extend `infra-smoke` to POST unsigned and assert HTTP 503 `{"detail":"GitHub App is not configured"}`, proving nginx reaches FastAPI rather than the SPA or 405.

## Routing and claims
Normalize repository names with `strip().lower()` on writes and comparisons. Use case-insensitive queries so existing mixed-case configs, conflicts, and previews still match without migrating data. Staged configs (enabled, unlinked) remain saveable but are excluded from all routing, including legacy payloads, until linked.

Require every enabled linked claim to verify installation access and, for non-admins, the claimer's linked GitHub identity access. Preserve only the admin exemption from the claimer identity check; admins still require installation verification. Definitive GitHub 4xx access/credential rejections (except 429), missing claimer identity, and invalid token-mint requests reject. Transient failures (429, 5xx, network errors, timeouts) return 503 and preserve prior config/mapping state. Always mint installation tokens fresh; delete the token cache.

## Signed PR close cleanup
For signed `pull_request.closed` deliveries, dedup delivery ID before side effects using the existing unique `GitHubWebhookDelivery` table, without migration. Store the receipt under one real project: a matching preview's project when one exists (deterministic first), otherwise the resolved project; never invent a project. If unresolved with no matching preview, return ignored. Query open previews by normalized repo+PR across all projects, including after relinks/reassignments.

Commit the receipt before teardown. Report removal failures: the close path marks `closed` and sets `closed_at` only after container and route removal succeed (not-found counts as success). Failure leaves `closed_at` null and status `close_pending`. GC selects pending-close rows regardless of TTL, retries removal, and marks terminal only after success. Duplicate receipts do nothing.

## Tests
Add API and unit tests for staged/unlinked resolution, all claim outcomes with state preservation, fresh mints, case-insensitive routing/conflicts/previews, duplicate and unresolved cross-project closes, receipt project selection, and retryable failed teardown/GC. The Compose smoke asserts the proxied webhook response.
