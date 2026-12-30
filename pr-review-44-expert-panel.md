# PR #44 Expert Panel Review - FEAT-013 Managed Session Lifecycle

Review target: `opensoft/AgentTower#44`
Base: `origin/main`
Head: `013-managed-session-lifecycle` / `314664b7dc0e836f1e4ddd779bda8d14cf93c85e`
Review worktree: `/tmp/agenttower-pr44-review` inside `py-bench`
Output destination: local file only. No GitHub comment/review was posted.

## Swarm Status

Subagents were available and used. Completed expert passes:

- software pattern architecture expert
- optimization/performance expert
- security expert
- QA/testing expert
- reliability/concurrency expert
- data/schema/migration expert
- API/contracts/integration expert
- observability/operations expert
- maintainability/refactoring expert

The first master coordinator subagent failed during an auth refresh-token event. Subsequent subagents spawned successfully, so the final coordinator synthesis was performed locally from the completed expert outputs plus local verification.

## Findings

### P1 - `app.managed_*` methods bypass the FEAT-011 app-session gate

`app.*` methods, except `app.preflight` and `app.hello`, are required to validate `params.app_session_token` and return `app_session_required`/`app_session_expired` when missing or stale. The new managed app handlers only perform the host-peer check before reading or mutating state.

References:

- `docs/app-contract-client-guide.md:73`
- `specs/011-app-backend-contract/contracts/app-methods.md:24`
- `specs/011-app-backend-contract/contracts/app-methods.md:26`
- `src/agenttower/managed_sessions/handlers/app.py:116`
- `src/agenttower/managed_sessions/handlers/app.py:332`
- `src/agenttower/managed_sessions/handlers/app.py:383`
- `src/agenttower/managed_sessions/handlers/app.py:433`
- `src/agenttower/managed_sessions/handlers/app.py:482`
- `src/agenttower/managed_sessions/handlers/app.py:529`
- `src/agenttower/managed_sessions/handlers/app.py:575`
- `src/agenttower/managed_sessions/handlers/app.py:641`

Impact: a host peer can call `app.managed_layout_create`, managed reads, remove, and recreate without first calling `app.hello`. That breaks the FEAT-011 contract and loses app-session attribution for operator mutations.

Recommendation: preserve the existing host-only-first ordering, then call `gate_session_required(params, peer_uid)` at the top of every `app.managed_*` handler except no exceptions because these are not `app.preflight`/`app.hello`. Add contract tests for missing, invalid, and valid `app_session_token` on every new managed app method.

### P1 - Managed lifecycle events are not emitted or persisted through production socket paths

The service emits FEAT-013 lifecycle events only when `event_emitter` is provided, but the app and CLI handlers call `create_layout`, `remove_pane`, and `recreate_pane` without one. The background spawn path tries to get `queue_audit_writer.append_managed_event`, but `QueueAuditWriter` does not expose that method. Recovery is also invoked without an emitter.

References:

- `specs/013-managed-session-lifecycle/spec.md:151`
- `src/agenttower/managed_sessions/service.py:516`
- `src/agenttower/managed_sessions/service.py:1215`
- `src/agenttower/managed_sessions/service.py:1500`
- `src/agenttower/managed_sessions/handlers/app.py:206`
- `src/agenttower/managed_sessions/handlers/app.py:560`
- `src/agenttower/managed_sessions/handlers/app.py:618`
- `src/agenttower/managed_sessions/handlers/cli.py:309`
- `src/agenttower/managed_sessions/handlers/cli.py:747`
- `src/agenttower/managed_sessions/handlers/cli.py:814`
- `src/agenttower/managed_sessions/daemon_boot.py:213`
- `src/agenttower/managed_sessions/daemon_boot.py:216`
- `src/agenttower/routing/audit_writer.py:124`
- `src/agenttower/daemon.py:1012`
- `tests/contract/test_managed_dispatch.py:567`

Impact: production create/remove/recreate/recovery paths persist state but omit the required JSONL lifecycle/audit events. Current tests mostly validate direct service callbacks, not the actual handler/daemon writer path.

Recommendation: add a real FEAT-013 event writer/adapter over the JSONL event writer, pass it into every socket mutation path and daemon recovery/spawn path, and add handler-level tests that assert events reach the persisted JSONL surface.

### P1 - Stage timeout wrapper does not actually bound hung stage calls

`run_stage_with_retry()` uses `future.result(timeout=...)`, but the `ThreadPoolExecutor` is inside a `with` block. On timeout, exiting the context calls `shutdown(wait=True)`, so the caller still waits for the hung worker to return. Production forwards `stage_timeout_seconds=30` into `spawn_layout_in_background`, which holds the per-container serializer lock while it processes panes.

References:

- `src/agenttower/managed_sessions/_retry.py:138`
- `src/agenttower/managed_sessions/_retry.py:143`
- `src/agenttower/managed_sessions/service.py:688`
- `src/agenttower/managed_sessions/service.py:700`
- `src/agenttower/managed_sessions/daemon_boot.py:230`
- `tests/contract/test_managed_fr013_retry.py:133`

Impact: one stuck tmux/register/log-attach backend can still block later managed operations for that container indefinitely, despite the intended per-stage timeout.

Recommendation: enforce timeout at the subprocess/adapter layer or avoid blocking executor shutdown after timeout. Add an elapsed-time regression test proving a slow callable returns near the configured timeout budget.

### P1 - Managed read handlers use shared daemon SQLite connection without `state_tx_lock`

The daemon shares `worker_conn` across threads with `check_same_thread=False` and documents that all users must serialize through `worker_tx_lock`. Several managed list/detail and peer-scope reads call DAO helpers directly on `ctx.state_conn` without the lock.

References:

- `src/agenttower/daemon.py:354`
- `src/agenttower/daemon.py:361`
- `src/agenttower/managed_sessions/handlers/app.py:367`
- `src/agenttower/managed_sessions/handlers/app.py:375`
- `src/agenttower/managed_sessions/handlers/app.py:405`
- `src/agenttower/managed_sessions/handlers/app.py:412`
- `src/agenttower/managed_sessions/handlers/app.py:504`
- `src/agenttower/managed_sessions/handlers/cli.py:525`
- `src/agenttower/managed_sessions/handlers/cli.py:536`
- `src/agenttower/managed_sessions/handlers/cli.py:563`
- `src/agenttower/managed_sessions/handlers/cli.py:580`
- `src/agenttower/managed_sessions/handlers/cli.py:670`
- `src/agenttower/managed_sessions/handlers/cli.py:689`
- `src/agenttower/managed_sessions/handlers/cli.py:728`

Impact: polling list/detail during spawn, sweep, recovery, or routing writes can interleave unguarded reads on the same SQLite connection, risking `sqlite3.OperationalError`, cursor/transaction conflicts, or inconsistent multi-query responses.

Recommendation: centralize managed-session DAO access behind helpers that wrap all `ctx.state_conn` reads in `tx_guard(ctx.state_tx_lock)`, or use short-lived read-only connections for read handlers.

### P2 - Remove performs irreversible side effects before durable state transition

`remove_pane()` kills the tmux pane and runs route/log cleanup before opening the transaction that marks the pane/layout removed.

References:

- `src/agenttower/managed_sessions/service.py:1140`
- `src/agenttower/managed_sessions/service.py:1152`
- `src/agenttower/managed_sessions/service.py:1173`
- `specs/013-managed-session-lifecycle/spec.md:146`

Impact: a daemon crash or SQLite failure after kill/cleanup but before commit leaves durable state as ready/degraded while the underlying pane is gone and cleanup has already run.

Recommendation: record durable remove intent/state before side effects, or commit `removed` first and make kill/cleanup idempotent post-commit with recovery/retry coverage.

### P2 - Boot recovery outcome is not surfaced through status/diagnostics

`DaemonContext` has `managed_reconcile_outcome` documented as available for status/diagnostics, and daemon boot passes it into the context, but `_status` does not include a managed recovery block.

References:

- `src/agenttower/socket_api/methods.py:97`
- `src/agenttower/daemon.py:1051`
- `src/agenttower/socket_api/methods.py:205`
- `tests/unit/test_socket_api_methods.py:173`

Impact: operators cannot tell from `status` whether managed recovery ran, was skipped, or left container rows untouched after a list-panes failure.

Recommendation: add a managed/recovery section to `status` and update tests to assert skipped/running/completed recovery state and counts.

### P2 - Per-container recovery failures lose actionable diagnostics

`reconcile()` catches `tmux_list_panes_fn` exceptions and logs only the container id, not the exception class/message, and emits no structured event/status signal.

References:

- `src/agenttower/managed_sessions/recovery.py:177`
- `src/agenttower/managed_sessions/recovery.py:180`

Impact: a docker/tmux outage during boot recovery can look like no recovery was needed unless the operator tails logs, and even then the log lacks the failure reason.

Recommendation: include exception class/message in the warning, and surface per-container skipped recovery in the managed recovery status/event surface.

### P2 - `managed_pane.container_id` can drift from parent layout container

The schema denormalizes `managed_pane.container_id`, and that field drives label/tmux uniqueness and recovery/list scoping. The FK only checks `layout_id`; the schema/DAO does not enforce that the pane container matches its parent layout container.

References:

- `src/agenttower/state/schema.py:812`
- `src/agenttower/managed_sessions/dao.py:137`

Impact: a direct DAO or future caller bug can persist a pane under layout `C1` while scoping/recovery treats the pane as `C2`. That creates hard-to-debug uniqueness and visibility errors.

Recommendation: add a composite parent key/FK, insert/update trigger, or DAO validation that verifies the parent layout container before insert. Add a regression test for mismatched layout/pane container ids.

### P3 - Recreate-chain invariants are not enforced below the service layer

The spec says a successor must point to a removed/failed predecessor and have `chain_depth = predecessor.chain_depth + 1`. The schema only checks FK existence plus `chain_depth BETWEEN 0 AND 16`, and DAO insert does not validate the invariant.

References:

- `src/agenttower/state/schema.py:827`
- `src/agenttower/managed_sessions/dao.py:137`

Impact: current service code enforces the rule, so this is mostly defense-in-depth. But future DAO callers or tests can persist impossible recreate chains.

Recommendation: add DAO validation or SQLite triggers if the invariant is meant to be storage-level, with tests for wrong predecessor state and wrong depth.

### P3 - Migration v9 repeats DDL on every current-version open

Migration v9 drops/recreates `ux_managed_pane_tmux_target`, and `_ensure_current_schema()` calls the v9 migration on every current-version open.

References:

- `src/agenttower/state/schema.py:874`
- `src/agenttower/state/schema.py:973`

Impact: a current-schema open performs unnecessary DDL repeatedly. That is not likely to corrupt data, but it undermines the usual idempotent-open expectation and may add avoidable startup churn.

Recommendation: inspect the existing index definition and only drop/recreate when the old pre-release index shape is present.

## Testing and Coverage Gaps

These are not all merge blockers by themselves, but they explain why the issues above were missed.

- `tests/contract/test_managed_hardening.py:274` claims unresolved-peer denial is tested, but the body only checks the resolver sentinel and never invokes a `managed.*` handler branch such as `src/agenttower/managed_sessions/handlers/cli.py:280`.
- `tests/contract/test_managed_daemon_boot.py` tests daemon-boot helpers and SimpleNamespace fixtures, but not the real daemon startup wiring around `src/agenttower/daemon.py:974`.
- `tests/integration/test_story1_create_standard_layout.py:322` explicitly says real `docker exec` tmux smoke is out of pytest, while `tests/conftest.py:32` forbids real Docker suite-wide. Add an opt-in bench smoke lane for `py-bench` that verifies production tmux creation, marker/title behavior, and removal.

## Validation Performed

Commands run inside `py-bench`:

```bash
cd /tmp/agenttower-pr44-review
git diff --check origin/main...HEAD
PYTHONPATH=src uv run pytest tests/contract/test_managed_fr013_retry.py tests/contract/test_managed_dispatch.py::test_app_create_emits_synchronous_lifecycle_events -q
PYTHONPATH=src uv run pytest -q tests/contract/test_managed_dispatch.py tests/contract/test_managed_daemon_boot.py
PYTHONPATH=src python3 -m pytest tests/contract/test_managed_migration.py tests/unit/test_schema_migration_v8.py tests/unit/test_schema_v4_migration_unit.py -q
```

Results reported by the panel/local checks:

- `git diff --check`: passed
- retry + dispatch focused tests: 9 passed
- managed dispatch + daemon boot focused tests: 46 passed
- schema/migration focused tests: 34 passed

Plain `uv run pytest` without `PYTHONPATH=src` failed collection in the temp review worktree with `ModuleNotFoundError: No module named agenttower`; focused tests were rerun with `PYTHONPATH=src`.

## Merge Readiness

Not ready to merge as-is. The app-session gate, lifecycle event persistence, timeout enforcement, and shared-connection locking issues are production-behavior bugs. The remaining P2/P3 findings and coverage gaps should be addressed or consciously deferred after those blockers are fixed.
