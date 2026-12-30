# PR #44 Expert Panel Re-Review - Fixed Local HEAD 391f624

Review target: `opensoft/AgentTower#44`
GitHub PR head at review time: `314664b7dc0e836f1e4ddd779bda8d14cf93c85e`
Reviewed fixed local commit: `391f624ba8c75a66921234a32eb215812e398821`
Base: `origin/main` / `6d1be4b73b1bd3e99bc9e5b6eab608870ef19e1d`
Review worktree: `/tmp/agenttower-pr44-rereview` inside `py-bench`
Output destination: local file only. No GitHub comment/review was posted.

Important: GitHub PR #44 had not been pushed to `391f624` yet. This review is for the local fixed candidate commit in the `013-managed-session-lifecycle` worktree.

## Swarm Status

Subagents were available and used. Completed expert passes:

- master review coordinator
- software pattern architecture expert
- reliability/concurrency expert
- data/schema/migration expert
- API/contracts/integration expert
- observability/operations expert

Security and QA second-wave agents timed out and were shut down. Their scopes were partially covered by local checks and the completed API/reliability/observability passes, but they did not produce independent final reports.

## Findings

### P1 - Recovery pane transitions and layout aggregation are still not atomic

`reconcile()` commits per-container pane transitions in one transaction, then recomputes and writes layout aggregate state in a later phase/transaction. The state-machine contract says per-container pane-state writes and layout aggregate recompute must be committed together. If the daemon crashes, or the DB write fails, after the pane transaction commits but before the layout update commits, panes can be left `failed` / `recovery_reattach` while the layout remains `ready` or `creating`. A later reconcile may not repair that stale layout because already-failed panes are excluded from the non-terminal recovery query.

References:

- `specs/013-managed-session-lifecycle/contracts/state-machine.md:90`
- `src/agenttower/managed_sessions/recovery.py:213`
- `src/agenttower/managed_sessions/recovery.py:247`
- `src/agenttower/managed_sessions/recovery.py:255`
- `src/agenttower/managed_sessions/recovery.py:267`
- `src/agenttower/managed_sessions/dao.py:526`

Recommendation: move layout aggregate recompute/update into the same `BEGIN IMMEDIATE` transaction as the pane transitions for that container. Emit recovery JSONL events only after that combined transaction commits.

### P1 - `app.managed_pane_promote_from_adopted` returns a code outside the closed registry

The app M8 stub returns `error.code = "not_implemented"`, and tests assert that value. But `not_implemented` is absent from the FEAT-011 app error registry and the FEAT-013 managed error registry. The handler comment says it is in FEAT-011’s closed set, but it is not.

References:

- `src/agenttower/managed_sessions/handlers/app.py:692`
- `src/agenttower/managed_sessions/handlers/app.py:697`
- `src/agenttower/app_contract/errors.py:55`
- `src/agenttower/managed_sessions/errors.py:44`
- `tests/contract/test_managed_dispatch.py:977`
- `tests/contract/test_managed_dispatch.py:984`

Impact: clients or tests validating `app.*` errors against the authoritative closed registry will reject this response.

Recommendation: either add `not_implemented` to the authoritative app contract registry with the intended details policy and versioning implications, or use a registered FEAT-013 code for the stub.

### P2 - Recovery emits per-pane JSONL events before transaction commit

`_transition_to_failed_reattach()` emits `managed_pane_pending_marker_cleared` and `managed_pane_state_changed` while `reconcile()` is still inside the explicit pane-state transaction. If a later pane update in the same transaction fails and rolls back, JSONL can report state changes that did not commit.

References:

- `src/agenttower/managed_sessions/recovery.py:213`
- `src/agenttower/managed_sessions/recovery.py:236`
- `src/agenttower/managed_sessions/recovery.py:247`
- `src/agenttower/managed_sessions/recovery.py:400`
- `src/agenttower/managed_sessions/recovery.py:402`
- `src/agenttower/managed_sessions/recovery.py:411`

Recommendation: buffer per-pane recovery events while mutating state, commit pane + layout state atomically, then emit buffered events after commit.

### P2 - Concurrent removes can repeat side effects and lifecycle events

`remove_pane()` reads the pane and checks `creating`/`removed` before acquiring the per-container serializer lock. It does not re-select the row inside the lock. Two concurrent removes can both read `ready`; the first commits `removed`, then the second proceeds with its stale `ready` row, repeats the DB update, reruns tmux kill/route/log cleanup hooks, and emits duplicate lifecycle events instead of taking the intended already-removed no-op path.

References:

- `src/agenttower/managed_sessions/service.py:1108`
- `src/agenttower/managed_sessions/service.py:1136`
- `src/agenttower/managed_sessions/service.py:1140`
- `src/agenttower/managed_sessions/service.py:1174`
- `src/agenttower/managed_sessions/service.py:1207`

Recommendation: after acquiring the serializer lock, re-select the pane under `tx_guard` and reapply the missing/creating/removed checks to the fresh row before transition or side effects.

### P2 - DAO invariant guard still relies on SQLite FK PRAGMA for missing parent/predecessor existence

`insert_pane()` now validates parent container consistency and terminal predecessor state only when `select_layout()` / `select_pane()` returns rows. If a direct DAO caller uses a SQLite connection with `PRAGMA foreign_keys` off, SQLite accepts orphan `layout_id` and dangling `predecessor_id`, and the DAO guard does not reject them. SQLite defaults foreign keys off; the production registry enables them, but direct DAO tests and future callers can use raw connections.

References:

- `src/agenttower/managed_sessions/dao.py:137`
- `src/agenttower/managed_sessions/dao.py:161`
- `src/agenttower/managed_sessions/dao.py:168`

Recommendation: make `_validate_pane_invariants()` reject a missing parent layout and missing predecessor explicitly, independent of the connection PRAGMA.

### P2 - Managed lifecycle event persistence is best-effort with no degraded signal or retry buffer

`make_managed_event_emitter()` catches `OSError`, logs, and drops the managed lifecycle event. The daemon wires create/remove/recreate/recovery directly to this emitter, bypassing the queue audit writer’s degraded buffer/drain/status behavior. Specs say managed lifecycle events are emitted through FEAT-008 JSONL and retained indefinitely in MVP, so permanent event loss on a bad `events.jsonl` mode or disk error is a contract/operations gap.

References:

- `specs/013-managed-session-lifecycle/spec.md:151`
- `specs/013-managed-session-lifecycle/spec.md:158`
- `specs/013-managed-session-lifecycle/research.md:207`
- `src/agenttower/managed_sessions/events.py:202`
- `src/agenttower/managed_sessions/events.py:213`
- `src/agenttower/managed_sessions/events.py:216`

Recommendation: either route managed lifecycle events through a durable writer with pending/drain/status semantics, or add an explicit managed-event persistence degraded block and retry buffer.

### P2 - Managed-methods contract shows failure envelopes with `ok: true`

The code returns failure envelopes with `ok: false`, but the managed-methods contract example says `Failure: {"ok": true, ... "error": ...}`.

Reference:

- `specs/013-managed-session-lifecycle/contracts/managed-methods.md:22`

Recommendation: change the contract example to `ok: false`.

### P3 - DAO invariant test header says chain depth is enforced, but implementation intentionally does not enforce it

`test_managed_dao_invariants.py` says `insert_pane` enforces `chain_depth == predecessor.chain_depth + 1`, while the implementation intentionally does not enforce that rule and the test later asserts arbitrary depth is accepted for terminal predecessors.

References:

- `tests/contract/test_managed_dao_invariants.py:7`
- `tests/contract/test_managed_dao_invariants.py:135`

Recommendation: update the module header so future reviewers do not believe a storage invariant exists when it is service-only.

### P3 - Managed sessions walkthrough is stale after daemon boot wiring landed

The walkthrough still says production end-to-end is gated on daemon-boot wiring follow-ups, but this fixed commit wires spawn backends, recovery, JSONL event emitter, and pending-marker sweep in daemon startup.

References:

- `docs/managed-sessions-quickstart-walkthrough.md:15`
- `docs/managed-sessions-quickstart-walkthrough.md:37`
- `docs/managed-sessions-quickstart-walkthrough.md:52`
- `src/agenttower/daemon.py:974`

Recommendation: update the walkthrough to reflect current production wiring and document the actual real-bench smoke command/process.

## Prior Finding Status

The fixed local HEAD appears to address the original first-pass blockers in these areas:

- `app.managed_*` now uses the FEAT-011 session gate with host-only-first ordering.
- Handler create/remove/recreate paths now pass a managed JSONL event emitter.
- Background spawn uses the managed JSONL emitter instead of the dead `queue_audit_writer.append_managed_event` lookup.
- Stage timeout no longer uses a blocking `ThreadPoolExecutor` context manager.
- Managed read handlers wrap shared `ctx.state_conn` reads with `tx_guard`.
- Remove is now durable-first before tmux/route/log side effects.
- Recovery skip diagnostics now include exception details and surface `containers_skipped` through status.
- Migration v9 avoids unconditional drop/recreate of the tmux-target uniqueness index.

## Validation Performed

Commands run inside `py-bench`:

```bash
cd /tmp/agenttower-pr44-rereview
git diff --check origin/main...HEAD
PYTHONPATH=src uv run pytest -q \
  tests/contract/test_managed_dispatch.py \
  tests/contract/test_managed_fr013_retry.py \
  tests/contract/test_managed_dao_invariants.py \
  tests/unit/test_schema_migration_v9_idempotent.py \
  tests/unit/test_socket_api_methods.py
PYTHONPATH=src uv run pytest -q \
  tests/contract/test_managed_recovery.py \
  tests/contract/test_managed_recovery_visibility.py \
  tests/contract/test_managed_pane_remove.py \
  tests/contract/test_managed_perf_sla.py
PYTHONPATH=src pytest -q \
  tests/contract/test_managed_fr013_retry.py \
  tests/contract/test_managed_pending_marker.py \
  tests/contract/test_managed_daemon_boot.py \
  tests/contract/test_managed_recovery.py \
  tests/contract/test_managed_pane_remove.py \
  tests/contract/test_managed_pane_recreate.py \
  tests/unit/test_daemon_feat009_boot.py \
  tests/contract/test_managed_dispatch.py \
  tests/contract/test_managed_dao_invariants.py \
  tests/unit/test_schema_migration_v9_idempotent.py \
  tests/unit/test_socket_api_methods.py
```

Observed results:

- `git diff --check`: passed
- focused prior-blocker suite: 100 passed
- recovery/remove/perf suite: 24 passed
- combined focused suite: 165 passed
- reliability subagent suite: 74 passed
- data/schema subagent suite: 32 passed
- API/contracts subagent suite: 75 passed

## Merge Readiness

Not ready to merge as-is. The recovery atomicity issue and the unregistered `not_implemented` app error code are merge blockers. The P2 issues should also be fixed or explicitly deferred with spec alignment before pushing this commit to PR #44.
