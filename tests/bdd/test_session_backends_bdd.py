"""BDD steps for session backends: Tern sidebar sessions with a headless subprocess fallback."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from hugin.config import RuntimeSettings
from hugin.models import CardStatus
from hugin.runner import WorkerRunner
from hugin.store import BoardStore, SimulatedClock

scenarios("../features/session_backends.feature")

POLL_SECONDS = 0.02
LONG_TURN_ARGV = [sys.executable, "-c", "import time; time.sleep(60)"]


@dataclass
class SessionCtx:
    doubles: Any
    root: Path
    store: BoardStore
    session_backend: str = "auto"
    headless_argv: list[str] | None = None
    takeover: dict[str, str] = field(default_factory=dict)
    _runner: WorkerRunner | None = None

    @property
    def runner(self) -> WorkerRunner:
        if self._runner is None:
            self._runner = WorkerRunner(
                store=self.store,
                adapter=self.doubles.adapter_type(headless_argv=self.headless_argv),
                workspace_dir=self.root,
                logs_dir=self.root / "logs",
                settings=RuntimeSettings(
                    session_backend=self.session_backend,
                    session_poll_seconds=POLL_SECONDS,
                    graceful_stop_seconds=2.0,
                ),
            )
            # Zero host state: never create real checkouts for the temporary workspace.
            self._runner.workspaces.config.fallback_order = ["direct"]
        return self._runner

    def status(self, card_id: str) -> str:
        card = self.store.get_card(card_id)
        assert card is not None
        return card.status.value

    def session(self, name: str) -> dict[str, Any]:
        found: dict[str, Any] | None = self.doubles.tern.session(name)
        assert found is not None, f"no session {name}"
        return found

    def wait_session(self, name: str) -> None:
        self.doubles.wait_until(lambda: self.doubles.tern.session(name) is not None)


@pytest.fixture
def ctx(tmp_path: Path, doubles: Any) -> Iterator[SessionCtx]:
    context = SessionCtx(doubles=doubles, root=tmp_path, store=BoardStore(tmp_path / "s.sqlite", clock=SimulatedClock()))
    yield context
    if context._runner is not None:
        for card in context.store.list_cards():
            context._runner.stop_worker(card.id)


@given("Tern is available")
def tern_available(ctx: SessionCtx) -> None:
    pass


@given(parsers.parse("Tern is {mode:w}"))
def tern_unavailable(ctx: SessionCtx, mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if mode == "absent":
        empty = ctx.root / "empty-bin"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))
    elif mode == "disabled":
        ctx.session_backend = "subprocess"
    elif mode == "unreachable":
        ctx.doubles.tern.set_down()
    else:
        assert mode == "available", mode


@given(parsers.parse('a running card "{card_id}"'))
def running_card(ctx: SessionCtx, card_id: str) -> None:
    ctx.store.create_card(card_id=card_id, title="Fix the race", status=CardStatus.RUNNING)


@given(parsers.parse('a running card "{card_id}" with a long headless turn'))
def running_card_long(ctx: SessionCtx, card_id: str) -> None:
    ctx.headless_argv = LONG_TURN_ARGV
    running_card(ctx, card_id)


@given(parsers.parse('a Tern session "{name}" left by an earlier release'))
def leftover_session(ctx: SessionCtx, name: str) -> None:
    subprocess.run(["tern", "new", "session", name, "--cwd", str(ctx.root), "--json", "--", "fake-agent"], check=True)


@when(parsers.parse('the card "{card_id}" is dispatched'))
def dispatch(ctx: SessionCtx, card_id: str) -> None:
    ctx.runner.dispatch(card_id)
    if ctx.headless_argv is not None:
        adapter: Any = ctx.runner.adapter
        ctx.doubles.wait_until(lambda: bool(adapter.spawned))


@then(parsers.parse('a Tern session "{name}" runs the worker in the card workspace and is kept open'))
def session_runs_worker(ctx: SessionCtx, name: str) -> None:
    ctx.wait_session(name)
    found = ctx.session(name)
    assert found["argv"][0] == "fake-agent"
    assert found["options"][found["options"].index("--cwd") + 1] == str(ctx.root)
    assert "--keep-open" in found["options"]


@when(parsers.parse('the Tern worker finishes its turn with "{text}"'))
def finish_turn(ctx: SessionCtx, text: str) -> None:
    ctx.wait_session("hug/fix-race--HUG-1")
    ctx.doubles.tern.finish_turn("hug/fix-race--HUG-1", text=text)
    ctx.runner.wait_for("HUG-1", timeout=10.0)


@when(parsers.parse('the Tern worker turn ends with the error "{error}"'))
def turn_errors(ctx: SessionCtx, error: str) -> None:
    ctx.wait_session("hug/fix-race--HUG-1")
    ctx.doubles.tern.finish_turn("hug/fix-race--HUG-1", stop_reason="error", error=error)


@when(parsers.parse("the Tern worker process exits with status {status:d}"))
def process_exits(ctx: SessionCtx, status: int) -> None:
    ctx.wait_session("hug/fix-race--HUG-1")
    ctx.doubles.tern.exit_process("hug/fix-race--HUG-1", status)


@when(parsers.parse('the Tern session "{name}" is closed by the human'))
@when(parsers.parse('the human closes the Tern session "{name}" after review'))
def human_closes(ctx: SessionCtx, name: str) -> None:
    ctx.wait_session(name)
    ctx.doubles.tern.close_session(name)


@when("the human moves the Tern worker to another window")
def move_worker(ctx: SessionCtx) -> None:
    ctx.wait_session("hug/fix-race--HUG-1")
    ctx.doubles.tern.move_to_window("hug/fix-race--HUG-1", "2")


@when(parsers.parse('the human takes over "{card_id}"'))
def take_over(ctx: SessionCtx, card_id: str) -> None:
    if ctx.headless_argv is None and ctx.status(card_id) == "running":
        ctx.wait_session("hug/fix-race--HUG-1")
    ctx.takeover = ctx.runner.takeover_card(card_id)


@when(parsers.parse('the worker submits passing evidence for "{card_id}"'))
def submit_evidence(ctx: SessionCtx, card_id: str) -> None:
    ctx.wait_session("hug/fix-race--HUG-1")
    ctx.store.submit_evidence(card_id=card_id, commit_sha="abc", test_cmd="pytest", exit_code=0, summary="green")


@when(parsers.parse('the human blocks "{card_id}"'))
def block(ctx: SessionCtx, card_id: str) -> None:
    ctx.wait_session("hug/fix-race--HUG-1")
    ctx.runner.block_card(card_id, reason="waiting")


@when(parsers.parse('the sessions of "{card_id}" are ended'))
def end_sessions(ctx: SessionCtx, card_id: str) -> None:
    ctx.runner.stop_worker(card_id)


@when(parsers.parse('the human unblocks "{card_id}" with "{note}"'))
def unblock(ctx: SessionCtx, card_id: str, note: str) -> None:
    ctx.runner.unblock_card(card_id, note=note)


@then(parsers.parse('card "{card_id}" is "{status}"'))
def card_is(ctx: SessionCtx, card_id: str, status: str) -> None:
    ctx.doubles.wait_until(lambda: ctx.status(card_id) == status)


@then(parsers.parse('the persisted report of "{card_id}" contains "{text}"'))
def report_contains(ctx: SessionCtx, card_id: str, text: str) -> None:
    ctx.runner.wait_for(card_id, timeout=10.0)
    card = ctx.store.get_card(card_id)
    assert card is not None and card.last_output_path
    assert text in Path(card.last_output_path).read_text(encoding="utf-8")


@then(parsers.parse('the Tern session "{name}" is still open'))
def still_open(ctx: SessionCtx, name: str) -> None:
    assert ctx.session(name)["exited"] is None


@then(parsers.parse('the Tern session "{name}" is closed'))
def is_closed(ctx: SessionCtx, name: str) -> None:
    assert ctx.doubles.tern.session(name) is None


@then(parsers.parse('the takeover mode is "{mode}"'))
def takeover_mode(ctx: SessionCtx, mode: str) -> None:
    assert ctx.takeover["mode"] == mode


@then(parsers.parse('the Tern session "{name}" is focused and was never killed'))
def focused_not_killed(ctx: SessionCtx, name: str) -> None:
    calls = ctx.doubles.tern.calls()
    assert any(c[:2] == ["focus", str(ctx.session(name)["id"])] for c in calls)
    assert [c for c in calls if c[0] == "kill"] == []


@then("no Tern session was created")
def no_session(ctx: SessionCtx) -> None:
    assert [c for c in ctx.doubles.tern.calls() if c[0] == "new"] == []


@then(parsers.parse('the Tern session "{name}" resumes the harness session with "{note}"'))
def resumes_with_note(ctx: SessionCtx, name: str, note: str) -> None:
    ctx.wait_session(name)
    resumes_harness(ctx, name)
    assert note in ctx.session(name)["argv"][-1]


@then(parsers.parse('the Tern session "{name}" resumes the harness session'))
def resumes_harness(ctx: SessionCtx, name: str) -> None:
    card = ctx.store.get_card("HUG-1")
    assert card is not None
    assert f"--resume={card.session_id}" in ctx.session(name)["argv"]


@then("the headless worker was stopped")
def worker_stopped(ctx: SessionCtx) -> None:
    adapter: Any = ctx.runner.adapter
    assert adapter.spawned[0].poll() is not None


@then(parsers.parse('the scheduler does not dispatch "{card_id}" again'))
def not_redispatched(ctx: SessionCtx, card_id: str) -> None:
    assert ctx.runner.dispatch_unclaimed_running_cards() == 0
    assert ctx.status(card_id) == "blocked"
