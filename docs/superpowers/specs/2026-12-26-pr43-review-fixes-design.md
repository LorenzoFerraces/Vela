# PR #43 Review Fixes — Design

## Scope and Git workflow

Work stays on one new local branch, `fix/pr43-review`, created from PR #43 head
`fdb0b4a07999ecd1219f9df9109645fdcf7f45af` without resetting history. Integrate
`dev` locally into the PR, resolving all 11 conflicts so both the webhook fixes
from #41 and the changes on `dev` are preserved. Keep migration history
continuous. Commit each fix separately. Do not push or merge to GitHub.

## Findings to address

1. **Same-ID webhook retry.** Permit retry for the same GitHub ID only when a
   cleaned-up pre-scheduling teardown failure left no delivery or build. It must
   be safe under concurrent redelivery: never replay a newer or closed build,
   and never reschedule an already scheduled delivery.
2. **Manual revoke visibility.** Persist manual revocation and expose
   `close_pending` until cleanup actually completes, then refresh the state to
   `closed`.
3. **Dry-run redaction.** Redact literal environment values across old/new
   values and every field, including `config`. Retain safe references so the
   diff remains meaningful. Exact projected limits remain allowed, with hourly
   accounting preserved.
4. **Worker liveness.** Persist worker heartbeats. Add a migration and recover
   jobs abandoned by dead workers, protecting healthy long-running jobs across
   multiple replicas.
5. **Traffic-router file publication.** Serialize shared file publication for
   the database traffic router across processes, including updates and deletion.
6. **CI health.** Fix Ruff and all remaining CI failures. Isolate CI host ports
   without changing production defaults.

## Verification

Add regression tests for every finding. Run the full backend, CLI, and
Playwright suites, plus lint, typechecks, and build. Validate real Compose,
including fresh PostgreSQL HA concurrency, migrations, and proxy smoke tests,
then tear it down.

No implementation plans or code in this change; this commit adds only this spec.
