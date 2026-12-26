# PR #43 Review Fixes — Design

## Scope and Git workflow

Work stays on one new local branch, `fix/pr43-review`, created from PR #43 head
`fdb0b4a07999ecd1219f9df9109645fdcf7f45af` without resetting history. Integrate
`dev` locally into the PR, resolving all 11 conflicts so both the webhook fixes
from #41 and the changes on `dev` are preserved. Keep migration history
continuous. Commit each fix separately. Do not push or merge to GitHub.

## Findings to address

1. **Same-ID webhook retry.** A failed preview replacement leaves a committed
   receipt but no worker. Allow same-ID retry after cleanup only for this
   pre-scheduling teardown failure. Preserve deduplication for scheduled
   deliveries, concurrent retries, and stale retries after a newer build or
   actual PR closure. Distinguish cleanup of the previous build from actual PR
   closure.
2. **Manual revoke visibility.** Persist manual revocation and expose
   `close_pending` until cleanup actually completes, then refresh the state to
   `closed`.
3. **Dry-run redaction.** Redact literal environment values across old/new
   values and every field, including `config`. Retain safe references so the
   diff remains meaningful.
4. **Compute quota limits.** Permit projected running containers, CPU, and
   memory equal to the limit and block projections above it. The first
   container under the limit succeeds. Preserve the hourly deploy boundary and
   quota reporting.
5. **Worker liveness.** Persist worker heartbeats. Add a migration and recover
   jobs abandoned by dead workers, protecting healthy long-running jobs across
   multiple replicas.
6. **Traffic-router file publication.** Serialize shared file publication for
   the database traffic router across processes, including updates and deletion.

## CI

Fix Ruff and all remaining CI failures. Isolate CI host ports without changing
production defaults.

## Verification

Add regression tests for every finding. Run the full backend, CLI, and
Playwright suites, plus lint, typechecks, and build. Validate real Compose,
including fresh PostgreSQL HA concurrency, migrations, and proxy smoke tests,
then tear it down.

No implementation plans or code in this change; this commit adds only this spec.
