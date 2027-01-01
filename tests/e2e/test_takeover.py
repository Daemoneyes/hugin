"""E2E: a human hold (Takeover/Block/Done/Reject) must never leave a headless turn running or restarting."""

from __future__ import annotations

import shlex
import threading
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import WAIT_SECONDS, FakeTern, HeldWorkerAdapter

from hugin.adapters import OmpAdapter
from hugin.config import RuntimeSettings, init_user_config, load_presets
from hugin.models import Card, CardStatus
from hugin.runner import WorkerRunner
from hugin.store import BoardStore, SimulatedClock
from hugin.workspaces import ResolvedWorkspace, WorkspaceManager

CARD_ID = "HUG-600"


def test_worker_timeout_blocks_and_preserves_checkout(tmp_path: Path, held_worker: HeldWorkerAdapter) -> None:
    clock = SimulatedClock()
    store = BoardStore(tmp_path / "board.sqlite", clock=clock)
    store.create_card(card_id=CARD_ID, title="Long task", status=CardStatus.RUNNING)
    runner = WorkerRunner(
        store=store,
        adapter=held_worker,
        workspace_dir=tmp_path,
        logs_dir=tmp_path / "logs",
        settings=RuntimeSettings(worker_timeout_seconds=60.0),
    )

    assert runner.dispatch(CARD_ID)
    assert held_worker.spawned.wait(timeout=WAIT_SECONDS)
    checkout = store.get_card(CARD_ID)
    assert checkout is not None and checkout.active_checkout_path

    clock.advance(60.0)
    assert runner.enforce_worker_timeouts() == 1
    runner.wait_for(CARD_ID, timeout=WAIT_SECONDS)

    timed_out = store.get_card(CARD_ID)
    assert timed_out is not None
    assert timed_out.status == CardStatus.BLOCKED
    assert timed_out.active_checkout_path == checkout.active_checkout_path
    assert Path(timed_out.active_checkout_path).is_dir()
    timeline = "\n".join(entry.text for entry in store.list_timeline(CARD_ID))
    assert "elapsed=60.0s" in timeline
    assert "limit=60.0s" in timeline
    assert [run["outcome"] for run in store.list_worker_runs(CARD_ID)] == ["timed_out"]


def test_worker_timeout_zero_disables_circuit_breaker(tmp_path: Path, held_worker: HeldWorkerAdapter) -> None:
    clock = SimulatedClock()
    store = BoardStore(tmp_path / "board.sqlite", clock=clock)
    store.create_card(card_id=CARD_ID, title="Long task", status=CardStatus.RUNNING)
    runner = WorkerRunner(
        store=store,
        adapter=held_worker,
        workspace_dir=tmp_path,
        logs_dir=tmp_path / "logs",
        settings=RuntimeSettings(worker_timeout_seconds=0.0),
    )

    assert runner.dispatch(CARD_ID)
    assert held_worker.spawned.wait(timeout=WAIT_SECONDS)
    clock.advance(7200.0)

    assert runner.enforce_worker_timeouts() == 0
    assert _status(store) == CardStatus.RUNNING
    runner.block_card(CARD_ID, reason="end of test")
    runner.wait_for(CARD_ID, timeout=WAIT_SECONDS)


def _board(tmp_path: Path, **card_fields: str) -> BoardStore:
    store = BoardStore(tmp_path / "board.sqlite", clock=SimulatedClock())
    store.create_card(card_id=CARD_ID, title="Long task", status=CardStatus.RUNNING, **card_fields)  # type: ignore[arg-type]
    return store


def _status(store: BoardStore, card_id: str = CARD_ID) -> CardStatus:
    card = store.get_card(card_id)
    assert card is not None
    return card.status


def _started_turns(store: BoardStore) -> int:
    return sum(e.text.startswith("Started ") for e in store.list_timeline(CARD_ID))


def _runner(tmp_path: Path, store: BoardStore, adapter: HeldWorkerAdapter) -> WorkerRunner:
    return WorkerRunner(store=store, adapter=adapter, workspace_dir=tmp_path, logs_dir=tmp_path / "logs")


def test_takeover_during_workspace_preparation_never_starts_a_turn(
    tmp_path: Path, held_worker: HeldWorkerAdapter, fake_tern: FakeTern
) -> None:
    preparing = threading.Event()
    finish_preparing = threading.Event()

    class SlowWorkspaces(WorkspaceManager):
        def ensure_workspace(
            self,
            *,
            base_dir: Path,
            card_id: str,
            isolation: str,
            reset: bool = False,
            require_isolated: bool = False,
        ) -> ResolvedWorkspace:
            preparing.set()
            assert finish_preparing.wait(timeout=WAIT_SECONDS)
            return ResolvedWorkspace(path=base_dir, provider="direct")

    held_worker.name = "held"  # only the mock adapter skips workspace preparation
    store = _board(tmp_path)
    runner = WorkerRunner(
        store=store,
        adapter=held_worker,
        workspace_dir=tmp_path,
        workspaces=SlowWorkspaces(),
        logs_dir=tmp_path / "logs",
    )
    runner.dispatch(CARD_ID)
    assert preparing.wait(timeout=WAIT_SECONDS)

    runner.takeover_card(CARD_ID)
    finish_preparing.set()
    runner.wait_for(CARD_ID, timeout=WAIT_SECONDS)

    assert held_worker.turns == 0
    assert _started_turns(store) == 0
    assert _status(store) == CardStatus.BLOCKED


def test_takeover_between_turn_start_and_spawn_stops_the_late_process(
    tmp_path: Path, held_worker: HeldWorkerAdapter, fake_tern: FakeTern
) -> None:
    held_worker.allow_spawn.clear()
    store = _board(tmp_path)
    runner = _runner(tmp_path, store, held_worker)
    runner.dispatch(CARD_ID)
    assert held_worker.turn_started.wait(timeout=WAIT_SECONDS)

    runner.takeover_card(CARD_ID)
    held_worker.allow_spawn.set()
    runner.wait_for(CARD_ID, timeout=WAIT_SECONDS)

    assert [p.poll() is not None for p in held_worker.procs] == [True]
    assert _status(store) == CardStatus.BLOCKED
    assert [r["outcome"] for r in store.list_worker_runs(CARD_ID)] == ["stopped"]


@pytest.mark.parametrize(
    ("hold", "held_status"),
    [
        (lambda r: r.takeover_card(CARD_ID), CardStatus.BLOCKED),
        (lambda r: r.block_card(CARD_ID, reason="wait"), CardStatus.BLOCKED),
        (lambda r: r.reject_card(CARD_ID), CardStatus.BLOCKED),
        (lambda r: r.complete_card(CARD_ID), CardStatus.DONE),
    ],
    ids=["takeover", "block", "reject", "done"],
)
def test_human_hold_lands_before_the_worker_is_signalled(
    tmp_path: Path,
    held_worker: HeldWorkerAdapter,
    fake_tern: FakeTern,
    hold: Callable[[WorkerRunner], object],
    held_status: CardStatus,
) -> None:
    store = _board(tmp_path)
    runner = _runner(tmp_path, store, held_worker)
    status_at_exit: list[CardStatus] = []
    held_worker.after_exit = lambda card: status_at_exit.append(_status(store, card.id))
    runner.dispatch(CARD_ID)
    assert held_worker.spawned.wait(timeout=WAIT_SECONDS)

    hold(runner)
    runner.wait_for(CARD_ID, timeout=WAIT_SECONDS)

    # A scheduler tick at any point after the signal already sees a card it must not dispatch.
    assert status_at_exit == [held_status]
    assert runner.dispatch_unclaimed_running_cards() == 0
    assert _status(store) == held_status
    assert held_worker.turns == 1


def test_taken_over_card_is_only_resumed_by_an_explicit_unblock(
    tmp_path: Path, held_worker: HeldWorkerAdapter, fake_tern: FakeTern
) -> None:
    store = BoardStore(tmp_path / "board.sqlite", clock=SimulatedClock())
    store.create_card(card_id="HUG-599", title="Dependency", status=CardStatus.RUNNING)
    store.create_card(card_id=CARD_ID, title="Dependent", status=CardStatus.RUNNING, depends_on_ids=["HUG-599"])
    runner = _runner(tmp_path, store, held_worker)

    runner.takeover_card(CARD_ID)
    store.force_done("HUG-599")  # completing the dependency must not hand the session back to a worker
    runner.dispatch(CARD_ID)  # a dispatch queued before the takeover lands late

    assert runner.dispatch_unclaimed_running_cards() == 0
    assert _status(store) == CardStatus.BLOCKED
    assert held_worker.turns == 0

    runner.unblock_card(CARD_ID, note="hand back")
    assert held_worker.turn_started.wait(timeout=WAIT_SECONDS)
    assert held_worker.turns == 1
    runner.block_card(CARD_ID, reason="end of test")
    runner.wait_for(CARD_ID, timeout=WAIT_SECONDS)


def test_takeover_keeps_review_state_and_an_existing_block_reason(
    tmp_path: Path, held_worker: HeldWorkerAdapter, fake_tern: FakeTern
) -> None:
    store = _board(tmp_path)
    runner = _runner(tmp_path, store, held_worker)
    store.mark_needs_review(card_id=CARD_ID, commit_sha="abc", test_cmd="t", summary="ok")
    runner.takeover_card(CARD_ID)
    assert _status(store) == CardStatus.NEEDS_REVIEW

    store.block_card(CARD_ID, reason="waiting for upstream")
    runner.takeover_card(CARD_ID)
    card = store.get_card(CARD_ID)
    assert card is not None and card.blocked_reason == "waiting for upstream"


def test_respawn_after_takeover_clears_the_takeover_reason(tmp_path: Path, fake_tern: FakeTern) -> None:
    store = _board(tmp_path)
    runner = WorkerRunner(
        store=store, adapter=OmpAdapter(), workspace_dir=tmp_path, logs_dir=tmp_path / "logs"
    )
    runner.takeover_card(CARD_ID)
    store.respawn_card(card_id=CARD_ID)

    card = store.get_card(CARD_ID)
    assert card is not None and (card.status, card.blocked_reason) == (CardStatus.RUNNING, "")


def test_takeover_without_tern_returns_shell_safe_preset_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "cfg"
    init_user_config(cfg_dir)
    workspace = tmp_path / "my repo"
    workspace.mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    store = _board(tmp_path, preset="deep", workspace_dir=str(workspace))
    runner = WorkerRunner(
        store=store,
        adapter=OmpAdapter(config_dir=cfg_dir),
        workspace_dir=tmp_path,
        config_dir=cfg_dir,
        logs_dir=tmp_path / "logs",
    )

    res = runner.takeover_card(CARD_ID)

    card: Card | None = store.get_card(CARD_ID)
    assert card is not None
    spec = load_presets(cfg_dir)["deep"]
    assert res["mode"] == "command_only"
    assert shlex.split(res["command"]) == [
        "cd",
        str(workspace),
        "&&",
        "env",
        f"HUGIN_CARD_ID={CARD_ID}",
        "HUGIN_TAKEOVER=1",
        "omp",
        f"--resume={card.session_id}",
        f"--model={spec.default_model}",
        f"--smol={spec.smol_model}",
        f"--slow={spec.slow_model}",
        f"--plan={spec.plan_model}",
    ]
