"""FEAT-013 legacy ``managed.*`` CLI handler contract tests (M1-M7).

``test_managed_dispatch.py`` drives most list / detail / remove / recreate
behavior through the ``app.managed_*`` namespace. The legacy CLI handlers
in ``managed_sessions/handlers/cli.py`` are separate code with their own
envelope and — unlike the host-only app handlers — accept bench-container
peers, so the R12 peer-scoping rules only exist here. This module covers:

* request-shape validation and incomplete daemon wiring for each method;
* M2-M5 payloads, filters and pagination;
* M6 / M7 lifecycle results, error translation and backend plumbing;
* R12 scoping for bench-container peers, including fail-closed cases.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from agenttower.agents.peer_detection import UNRESOLVED_PEER
from agenttower.managed_sessions.handlers import cli
from agenttower.managed_sessions.recovery import reconcile
from agenttower.managed_sessions.serializer import ContainerSerializer
from agenttower.managed_sessions.service import spawn_layout_in_background
from agenttower.socket_api import methods
from agenttower.socket_api.methods import DISPATCH
from agenttower.state.schema import _apply_migration_v9

PEER_UID = 1000
ALPHA = "bench-alpha"
BETA = "bench-beta"


# ─── fixtures + helpers ──────────────────────────────────────────────────


@pytest.fixture()
def conn() -> Iterator[sqlite3.Connection]:
    c = sqlite3.connect(":memory:")
    c.execute("PRAGMA foreign_keys = ON")
    c.execute("CREATE TABLE agents (agent_id TEXT PRIMARY KEY)")
    c.execute(
        "CREATE TABLE containers ("
        "  container_id TEXT PRIMARY KEY,"
        "  active INTEGER NOT NULL DEFAULT 1"
        ")"
    )
    c.executemany(
        "INSERT INTO containers (container_id) VALUES (?)", [(ALPHA,), (BETA,)]
    )
    _apply_migration_v9(c)
    c.commit()
    yield c
    c.close()


@pytest.fixture()
def ctx(conn: sqlite3.Connection) -> Any:
    return SimpleNamespace(state_conn=conn, managed_serializer=ContainerSerializer())


@pytest.fixture(autouse=True)
def host_peer(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Default every test to a host peer; ``bench_peer`` overrides it."""
    monkeypatch.setenv("AGENTTOWER_TEST_FORCE_HOST_PEER", "1")
    methods._set_request_peer_context(peer_pid=os.getpid())
    yield
    methods._clear_request_peer_context()


@pytest.fixture()
def bench_peer(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Make later calls come from the container with this kernel cgroup id.

    Only the ``/proc`` lookup is replaced: the id still goes through the
    handler's registry matcher, as it does in production.
    """

    def become(raw_id: str) -> None:
        def resolve(pid: int, *, container_matcher: Any = None) -> str:
            return container_matcher(raw_id) or UNRESOLVED_PEER

        monkeypatch.setattr(methods, "_peer_is_host_process", lambda pid: False)
        monkeypatch.setattr(
            "agenttower.agents.peer_detection.resolve_peer_container_id", resolve
        )

    return become


def _call(ctx: Any, method: str, params: Any = None) -> dict[str, Any]:
    return DISPATCH[method](ctx, params, PEER_UID)


def _ok(resp: dict[str, Any]) -> dict[str, Any]:
    assert resp["ok"] is True, resp
    return resp["result"]


def _error(resp: dict[str, Any], code: str) -> dict[str, Any]:
    assert resp["ok"] is False, resp
    assert resp["error"]["code"] == code, resp
    return resp["error"]


def _create(ctx: Any, container_id: str = ALPHA, **extra: Any) -> dict[str, Any]:
    params = {
        "container_id": container_id,
        "template_name": "1m+2s",
        "tmux_session_name": f"session-{container_id[:12]}",
        **extra,
    }
    return _ok(_call(ctx, "managed.layout.create", params))


def _create_ready(ctx: Any, container_id: str = ALPHA) -> dict[str, Any]:
    """Create a layout and drive its panes to ``ready``."""
    layout = _create(ctx, container_id)

    def register(pane: Any, tmux_pane_id: str) -> dict[str, Any]:
        agent_id = f"agent-{pane.id}"
        ctx.state_conn.execute("INSERT INTO agents VALUES (?)", (agent_id,))
        return {"ok": True, "agent_id": agent_id}

    spawn_layout_in_background(
        layout["layout_id"],
        conn=ctx.state_conn,
        serializer=ctx.managed_serializer,
        tmux_spawn_fn=lambda pane: {
            "ok": True,
            "tmux_pane_id": f"%{pane.tmux_pane_index}",
            "launch_alive": True,
        },
        register_fn=register,
        log_attach_fn=lambda pane, agent_id: {"ok": True},
    )
    return layout


# ─── request shape + daemon wiring ───────────────────────────────────────


@pytest.mark.parametrize(
    ("method", "field"),
    [
        ("managed.layout.create", "container_id"),
        ("managed.layout.detail", "layout_id"),
        ("managed.pane.detail", "pane_id"),
        ("managed.pane.remove", "pane_id"),
        ("managed.pane.recreate", "predecessor_pane_id"),
    ],
)
@pytest.mark.parametrize("params", [None, {}, "not-an-object"])
def test_missing_required_id_fails_validation(
    ctx: Any, method: str, field: str, params: Any
) -> None:
    error = _error(_call(ctx, method, params), "validation_failed")
    assert error["details"] == {"field": field, "reason": "missing or empty"}


@pytest.mark.parametrize("method", ["managed.layout.list", "managed.pane.list"])
def test_list_treats_non_object_params_as_no_filters(ctx: Any, method: str) -> None:
    assert _ok(_call(ctx, method, None)) == {"items": [], "next": None}


def test_promote_tolerates_malformed_params(ctx: Any) -> None:
    for params in (None, {"agent_id": 7}):
        _error(_call(ctx, "managed.pane.promote_from_adopted", params), "not_implemented")


@pytest.mark.parametrize(
    ("method", "params", "field"),
    [
        ("managed.layout.create", {"launch_command_overrides": ["x"]}, "launch_command_overrides"),
        ("managed.layout.create", {"idempotency_key": 5}, "idempotency_key"),
        ("managed.layout.create", {"template_name": ""}, "template_name"),
        ("managed.layout.create", {"tmux_session_name": 5}, "tmux_session_name"),
        ("managed.layout.list", {"after": 5}, "after"),
        ("managed.layout.list", {"state": "bogus"}, "state"),
        ("managed.layout.list", {"state": 5}, "state"),
        ("managed.pane.list", {"after": 5}, "after"),
        ("managed.pane.list", {"state": "bogus"}, "state"),
        ("managed.pane.list", {"layout_id": 5}, "layout_id"),
        (
            "managed.pane.recreate",
            {"predecessor_pane_id": "p", "launch_command_override": 5},
            "launch_command_override",
        ),
        (
            "managed.pane.recreate",
            {"predecessor_pane_id": "p", "idempotency_key": 5},
            "idempotency_key",
        ),
    ],
)
def test_malformed_optional_field_fails_validation(
    ctx: Any, method: str, params: dict[str, Any], field: str
) -> None:
    if method == "managed.layout.create":
        params = {
            "container_id": ALPHA,
            "template_name": "1m+2s",
            "tmux_session_name": "session-a",
            **params,
        }
    error = _error(_call(ctx, method, params), "validation_failed")
    assert error["details"]["field"] == field


_VALID_CREATE = {
    "container_id": ALPHA,
    "template_name": "1m+2s",
    "tmux_session_name": "session-a",
}


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("managed.layout.create", _VALID_CREATE),
        ("managed.layout.list", {}),
        ("managed.layout.detail", {"layout_id": "x"}),
        ("managed.pane.list", {}),
        ("managed.pane.detail", {"pane_id": "x"}),
        ("managed.pane.remove", {"pane_id": "x"}),
        ("managed.pane.recreate", {"predecessor_pane_id": "x"}),
    ],
)
def test_unwired_state_conn_returns_internal_error(
    ctx: Any, method: str, params: dict[str, Any]
) -> None:
    ctx.state_conn = None
    _error(_call(ctx, method, params), "internal_error")


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("managed.layout.create", _VALID_CREATE),
        ("managed.pane.remove", {"pane_id": "x"}),
        ("managed.pane.recreate", {"predecessor_pane_id": "x"}),
    ],
)
def test_unwired_serializer_returns_internal_error(
    ctx: Any, method: str, params: dict[str, Any]
) -> None:
    ctx.managed_serializer = None
    _error(_call(ctx, method, params), "internal_error")


@pytest.mark.parametrize(
    ("method", "service_fn", "params"),
    [
        ("managed.layout.create", "create_layout", _VALID_CREATE),
        ("managed.pane.remove", "remove_pane", {"pane_id": "x"}),
        ("managed.pane.recreate", "recreate_pane", {"predecessor_pane_id": "x"}),
    ],
)
def test_unexpected_service_error_does_not_leak_details(
    ctx: Any,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    service_fn: str,
    params: dict[str, Any],
) -> None:
    def boom(**kwargs: Any) -> None:
        raise RuntimeError("SELECT secret FROM private_path")

    monkeypatch.setattr(cli, service_fn, boom)
    error = _error(_call(ctx, method, params), "internal_error")
    assert error == {"code": "internal_error", "message": f"{method} failed"}


# ─── M1 — managed.layout.create ──────────────────────────────────────────


def test_create_replays_same_idempotency_key(ctx: Any) -> None:
    first = _create(ctx, idempotency_key="op-1")
    second = _create(ctx, idempotency_key="op-1")
    assert (first["replay"], second["replay"]) == (False, True)
    assert second["layout_id"] == first["layout_id"]
    assert len(_ok(_call(ctx, "managed.layout.list", {}))["items"]) == 1


def test_create_translates_service_validation_error(ctx: Any) -> None:
    resp = _call(
        ctx, "managed.layout.create", {**_VALID_CREATE, "tmux_session_name": "bad name!"}
    )
    error = _error(resp, "validation_failed")
    assert error["details"]["field"] == "tmux_session_name"


def test_create_reports_live_tmux_session_conflict(ctx: Any) -> None:
    probed: list[tuple[str, str]] = []

    def session_conflict(container_id: str, session_name: str) -> bool:
        probed.append((container_id, session_name))
        return True

    ctx.managed_spawn_backends = {"session_conflict": session_conflict}
    resp = _call(ctx, "managed.layout.create", _VALID_CREATE)
    _error(resp, "managed_session_name_conflict")
    assert probed == [(ALPHA, "session-a")]
    assert _ok(_call(ctx, "managed.layout.list", {}))["items"] == []


def test_create_without_container_registry_reports_container_not_found(
    ctx: Any,
) -> None:
    ctx.state_conn.execute("DROP TABLE containers")
    _error(_call(ctx, "managed.layout.create", _VALID_CREATE), "container_not_found")


# ─── M2 / M3 — managed.layout.list / detail ──────────────────────────────


def test_layout_list_reports_ready_counts_and_filters(ctx: Any) -> None:
    ready = _create_ready(ctx, ALPHA)
    creating = _create(ctx, BETA)

    items = {i["layout_id"]: i for i in _ok(_call(ctx, "managed.layout.list", {}))["items"]}
    assert set(items) == {ready["layout_id"], creating["layout_id"]}
    row = items[ready["layout_id"]]
    assert (row["state"], row["ready_pane_count"], row["origin"]) == ("ready", 3, "managed")
    assert items[creating["layout_id"]]["ready_pane_count"] == 0

    for params, expected in (
        ({"container_id": BETA}, creating),
        ({"state": "ready"}, ready),
        ({"state": "", "container_id": ALPHA}, ready),
    ):
        got = _ok(_call(ctx, "managed.layout.list", params))["items"]
        assert [i["layout_id"] for i in got] == [expected["layout_id"]]


def test_layout_list_paginates_without_gaps_or_repeats(ctx: Any) -> None:
    expected = {_create(ctx, ALPHA)["layout_id"], _create(ctx, BETA)["layout_id"]}
    first = _ok(_call(ctx, "managed.layout.list", {"limit": 1}))
    assert first["next"] == first["items"][0]["layout_id"]
    second = _ok(_call(ctx, "managed.layout.list", {"limit": 1, "after": first["next"]}))
    assert second["next"] is None
    assert {p["items"][0]["layout_id"] for p in (first, second)} == expected


@pytest.mark.parametrize("method", ["managed.layout.list", "managed.pane.list"])
def test_list_falls_back_to_default_limit_for_non_integer(ctx: Any, method: str) -> None:
    _create(ctx)
    assert _ok(_call(ctx, method, {"limit": "1"})) == _ok(_call(ctx, method, {}))


def test_layout_detail_hides_removed_panes_unless_requested(ctx: Any) -> None:
    layout = _create_ready(ctx)
    removed = layout["panes"][1]["pane_id"]
    _ok(_call(ctx, "managed.pane.remove", {"pane_id": removed}))

    params = {"layout_id": layout["layout_id"]}
    detail = _ok(_call(ctx, "managed.layout.detail", params))
    assert detail["container_id"] == ALPHA
    assert detail["intended_pane_count"] == 3
    assert detail["failed_stage"] is None
    assert removed not in [p["pane_id"] for p in detail["panes"]]
    assert len(detail["panes"]) == 2

    full = _ok(
        _call(ctx, "managed.layout.detail", {**params, "include_terminal_panes": True})
    )
    states = {p["pane_id"]: p["state"] for p in full["panes"]}
    assert len(states) == 3
    assert states[removed] == "removed"


def test_detail_reports_failed_stage_after_recovery(ctx: Any) -> None:
    layout = _create_ready(ctx)
    reconcile(
        conn=ctx.state_conn,
        serializer=ctx.managed_serializer,
        tmux_list_panes_fn=lambda container_id: [],  # every tmux pane is gone
    )
    detail = _ok(_call(ctx, "managed.layout.detail", {"layout_id": layout["layout_id"]}))
    assert (detail["state"], detail["failed_stage"]) == ("failed", "recovery_reattach")
    assert {p["failed_stage"] for p in detail["panes"]} == {"recovery_reattach"}


# ─── M4 / M5 — managed.pane.list / detail ────────────────────────────────


def test_pane_list_filters_and_paginates(ctx: Any) -> None:
    alpha = _create_ready(ctx, ALPHA)
    beta = _create(ctx, BETA)
    alpha_ids = [p["pane_id"] for p in alpha["panes"]]
    beta_ids = [p["pane_id"] for p in beta["panes"]]

    def ids(**params: Any) -> list[str]:
        return [p["pane_id"] for p in _ok(_call(ctx, "managed.pane.list", params))["items"]]

    assert sorted(ids()) == sorted(alpha_ids + beta_ids)
    assert ids(layout_id=alpha["layout_id"]) == alpha_ids
    assert ids(container_id=BETA) == beta_ids
    assert sorted(ids(state="ready")) == sorted(alpha_ids)

    first = _ok(_call(ctx, "managed.pane.list", {"container_id": ALPHA, "limit": 2}))
    rest = _ok(
        _call(
            ctx,
            "managed.pane.list",
            {"container_id": ALPHA, "limit": 2, "after": first["next"]},
        )
    )
    assert [p["pane_id"] for p in first["items"] + rest["items"]] == alpha_ids
    assert rest["next"] is None


def test_pane_detail_includes_predecessor_chain_on_request(ctx: Any) -> None:
    old = _create_ready(ctx)["panes"][0]["pane_id"]
    _ok(_call(ctx, "managed.pane.remove", {"pane_id": old}))
    new = _ok(_call(ctx, "managed.pane.recreate", {"predecessor_pane_id": old}))["pane_id"]

    plain = _ok(_call(ctx, "managed.pane.detail", {"pane_id": new}))
    assert (plain["role"], plain["label"], plain["chain_depth"]) == ("master", "m1", 1)
    assert plain["predecessor_id"] == old
    assert "predecessor_chain" not in plain
    assert "failed_stage" not in plain

    chained = _ok(
        _call(ctx, "managed.pane.detail", {"pane_id": new, "include_predecessor_chain": True})
    )
    assert chained["predecessor_chain"] == [
        {"pane_id": old, "state": "removed", "chain_depth": 0, "predecessor_id": None}
    ]


@pytest.mark.parametrize(
    ("method", "field", "code"),
    [
        ("managed.layout.detail", "layout_id", "managed_layout_not_found"),
        ("managed.pane.detail", "pane_id", "managed_pane_not_found"),
        ("managed.pane.remove", "pane_id", "managed_pane_not_found"),
        ("managed.pane.recreate", "predecessor_pane_id", "managed_pane_not_found"),
    ],
)
def test_unknown_id_returns_not_found(
    ctx: Any, method: str, field: str, code: str
) -> None:
    _error(_call(ctx, method, {field: "no-such-id"}), code)


# ─── M6 / M7 — managed.pane.remove / recreate ────────────────────────────


def test_remove_runs_each_wired_backend(ctx: Any) -> None:
    pane_id = _create_ready(ctx)["panes"][0]["pane_id"]
    calls: list[str] = []

    def backend(name: str) -> Callable[..., dict[str, Any]]:
        def run(*args: Any, **kwargs: Any) -> dict[str, Any]:
            calls.append(name)
            return {"ok": True}

        return run

    names = ["tmux_kill", "route_cleanup", "log_detach"]
    ctx.managed_spawn_backends = {n: backend(n) for n in names}
    result = _ok(_call(ctx, "managed.pane.remove", {"pane_id": pane_id}))
    assert result == {"pane_id": pane_id, "state": "removed"}
    assert sorted(calls) == sorted(names)


def test_remove_translates_closed_set_errors(ctx: Any) -> None:
    creating = _create(ctx)["panes"][0]["pane_id"]
    error = _error(
        _call(ctx, "managed.pane.remove", {"pane_id": creating}),
        "managed_pane_illegal_transition",
    )
    assert error["details"]["current_state"] == "creating"

    ctx.state_conn.execute("INSERT INTO agents VALUES ('adopted-1')")
    _error(
        _call(ctx, "managed.pane.remove", {"pane_id": "adopted-1"}),
        "managed_pane_protected_adopted",
    )


def test_recreate_links_predecessor_and_replays_key(ctx: Any) -> None:
    old = _create_ready(ctx)["panes"][0]["pane_id"]
    params = {"predecessor_pane_id": old, "idempotency_key": "redo-1"}
    _error(_call(ctx, "managed.pane.recreate", params), "managed_pane_illegal_recreate_source")

    _ok(_call(ctx, "managed.pane.remove", {"pane_id": old}))
    first = _ok(_call(ctx, "managed.pane.recreate", params))
    assert first["pane_id"] != old
    assert (first["predecessor_id"], first["chain_depth"]) == (old, 1)
    assert (first["state"], first["replay"]) == ("creating", False)

    second = _ok(_call(ctx, "managed.pane.recreate", params))
    assert (second["pane_id"], second["replay"]) == (first["pane_id"], True)


# ─── R12 — bench-container peer scoping ──────────────────────────────────


def _targeted_calls(layout: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Every request that names a resource in ``layout``'s container."""
    pane_id = layout["panes"][0]["pane_id"]
    return [
        ("managed.layout.create", {**_VALID_CREATE, "container_id": BETA}),
        ("managed.layout.list", {"container_id": BETA}),
        ("managed.layout.detail", {"layout_id": layout["layout_id"]}),
        ("managed.pane.list", {"container_id": BETA}),
        ("managed.pane.detail", {"pane_id": pane_id}),
        ("managed.pane.remove", {"pane_id": pane_id}),
        ("managed.pane.recreate", {"predecessor_pane_id": pane_id}),
    ]


def _assert_beta_is_off_limits(ctx: Any, layout: dict[str, Any]) -> None:
    before = list(ctx.state_conn.iterdump())
    for method, params in _targeted_calls(layout):
        error = _error(_call(ctx, method, params), "host_only")
        # FR-034a: never echo the peer's or the target's identity.
        assert error["details"] == {}, method
        assert BETA not in error["message"], method
    assert list(ctx.state_conn.iterdump()) == before


def test_bench_peer_cannot_touch_another_container(
    ctx: Any, bench_peer: Callable[[str], None]
) -> None:
    layout = _create_ready(ctx, BETA)
    bench_peer(ALPHA)
    _assert_beta_is_off_limits(ctx, layout)


def test_bench_peer_can_manage_its_own_container(
    ctx: Any, bench_peer: Callable[[str], None]
) -> None:
    bench_peer(ALPHA)
    layout = _create_ready(ctx, ALPHA)
    pane_id = layout["panes"][0]["pane_id"]
    _ok(_call(ctx, "managed.layout.detail", {"layout_id": layout["layout_id"]}))
    _ok(_call(ctx, "managed.pane.detail", {"pane_id": pane_id}))
    _ok(_call(ctx, "managed.pane.remove", {"pane_id": pane_id}))
    _ok(_call(ctx, "managed.pane.recreate", {"predecessor_pane_id": pane_id}))


def test_bench_peer_lists_are_scoped_to_its_container(
    ctx: Any, bench_peer: Callable[[str], None]
) -> None:
    _create(ctx, ALPHA)
    _create(ctx, BETA)
    bench_peer(ALPHA)
    for method in ("managed.layout.list", "managed.pane.list"):
        for params in ({}, {"container_id": ALPHA}):
            items = _ok(_call(ctx, method, params))["items"]
            assert {i["container_id"] for i in items} == {ALPHA}


@pytest.mark.parametrize(
    ("registered", "raw"),
    [("c" * 64, "c" * 12), ("c" * 12, "c" * 64), ("c" * 64, "c" * 64)],
)
def test_peer_id_matches_short_and_full_container_ids(
    ctx: Any, bench_peer: Callable[[str], None], registered: str, raw: str
) -> None:
    ctx.state_conn.execute("INSERT INTO containers (container_id) VALUES (?)", (registered,))
    bench_peer(raw)
    _create(ctx, registered)


@pytest.mark.parametrize("raw", ["", "f" * 64, "abcdefabcdef"])
def test_unmatched_or_ambiguous_peer_id_fails_closed(
    ctx: Any, bench_peer: Callable[[str], None], raw: str
) -> None:
    # Two registered containers share the 12-char prefix ``abcdefabcdef``.
    ctx.state_conn.executemany(
        "INSERT INTO containers (container_id) VALUES (?)",
        [("abcdefabcdef" + "0" * 52,), ("abcdefabcdef" + "1" * 52,)],
    )
    layout = _create_ready(ctx, BETA)
    bench_peer(raw)
    _assert_beta_is_off_limits(ctx, layout)


def test_missing_peer_credentials_fail_closed(ctx: Any) -> None:
    layout = _create_ready(ctx, BETA)
    methods._clear_request_peer_context()
    _assert_beta_is_off_limits(ctx, layout)


def test_peer_resolver_crash_fails_closed(
    ctx: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = _create_ready(ctx, BETA)

    def crash(pid: int, **kwargs: Any) -> str:
        raise OSError("/proc unreadable")

    monkeypatch.setattr(methods, "_peer_is_host_process", lambda pid: False)
    monkeypatch.setattr(
        "agenttower.agents.peer_detection.resolve_peer_container_id", crash
    )
    _assert_beta_is_off_limits(ctx, layout)
