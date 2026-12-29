"""BDD steps for the per-folder Merge Queue and automatic conflict resolution."""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from conftest import WAIT_SECONDS, ConflictWorkerAdapter, FakeOvnfs, wait_until
from pytest_bdd import given, parsers, scenarios, then, when

from hugin.mcp_server import serve_mcp_stdio
from hugin.models import Card, CardStatus
from hugin.runner import WorkerRunner
from hugin.store import BoardStore, SimulatedClock
from hugin.workspaces import OvnfsManager

scenarios("../features/merge_queue.feature")


@dataclass
class MergeCtx:
    store: BoardStore
    runner: WorkerRunner
    adapter: ConflictWorkerAdapter
    ovnfs: FakeOvnfs
    main: Path
    markers_seen: bool = False

    def card(self, card_id: str) -> Card:
        card = self.store.get_card(card_id)
        assert card is not None
        return card


@pytest.fixture
def ctx(tmp_path: Path, fake_ovnfs: FakeOvnfs) -> Iterator[MergeCtx]:
    main = tmp_path / "main"
    (main / "app").mkdir(parents=True)
    for name in ("a.txt", "b.txt"):
        (main / "app" / name).write_text("base\n", encoding="utf-8")
    store = BoardStore(tmp_path / "board.sqlite", clock=SimulatedClock())
    adapter = ConflictWorkerAdapter(store, script=[], resolved_text="one and two\n")
    runner = WorkerRunner(store=store, adapter=adapter, workspace_dir=main, logs_dir=tmp_path / "logs")
    yield MergeCtx(store=store, runner=runner, adapter=adapter, ovnfs=fake_ovnfs, main=main)
    adapter.release.set()


def _reviewed_card(ctx: MergeCtx, card_id: str, rel: str, text: str) -> None:
    title = f"Change of {card_id}"
    ctx.store.create_card(card_id=card_id, title=title, status=CardStatus.RUNNING)
    checkout = OvnfsManager().ensure_checkout(ctx.main, card_id)
    (checkout / rel).write_text(f"{text}\n", encoding="utf-8")
    ctx.store.set_active_workspace(card_id, checkout_path=str(checkout), provider="ovnfs")
    ctx.store.mark_needs_review(card_id=card_id, commit_sha="non-git", test_cmd="gates", summary=f"did {title}")


@given("a board whose cards work in ovnfs checkouts of one main folder")
def given_board(ctx: MergeCtx) -> None:
    assert ctx.main.is_dir()


@given(parsers.parse('a reviewed card "{card_id}" that rewrote "{rel}" as "{text}"'))
def given_reviewed(ctx: MergeCtx, card_id: str, rel: str, text: str) -> None:
    _reviewed_card(ctx, card_id, rel, text)


@given(parsers.parse('two reviewed cards that both rewrote "{rel}"'))
def given_colliding(ctx: MergeCtx, rel: str) -> None:
    _reviewed_card(ctx, "HUG-1", rel, "from one")
    _reviewed_card(ctx, "HUG-2", rel, "from two")


@given(parsers.parse('the conflict worker will "{actions}"'))
def given_script(ctx: MergeCtx, actions: str) -> None:
    ctx.adapter.script.extend(actions.split(", "))


@given("applying a checkout takes a while")
def given_slow_apply(ctx: MergeCtx) -> None:
    ctx.ovnfs.configure(apply_delay=0.3)


@given("applying a checkout fails outright")
def given_broken_apply(ctx: MergeCtx) -> None:
    ctx.ovnfs.configure(broken=True)


@given(parsers.parse('card "{card_id}" has failing verifier evidence'))
def given_failing_evidence(ctx: MergeCtx, card_id: str) -> None:
    ctx.store.submit_evidence(card_id=card_id, commit_sha="x", test_cmd="gates", exit_code=1, summary="red")


@given(parsers.parse('card "{card_id}" was interrupted while merging'))
def given_interrupted(ctx: MergeCtx, card_id: str) -> None:
    ctx.store.begin_merge(card_id)


@given(parsers.parse('card "{card_id}" is done with stale checkout metadata'))
def given_done_stale_checkout(ctx: MergeCtx, card_id: str) -> None:
    ctx.store.create_card(card_id=card_id, title="Already done", status=CardStatus.DONE)
    ctx.store.set_active_workspace(card_id, checkout_path="/gone/ovnfs/checkout", provider="ovnfs")


@when(parsers.parse('the merge is called for "{card_id}"'))
def when_merge_called_done(ctx: MergeCtx, card_id: str) -> None:
    ctx.runner.merge_card(card_id)



@given(parsers.parse('card "{card_id}" is auto-started depending on "{dep}"'))
@when(parsers.parse('card "{card_id}" is auto-started depending on "{dep}"'))
def auto_start(ctx: MergeCtx, card_id: str, dep: str) -> None:
    arguments = {"title": card_id, "auto_start": True, "depends_on_ids": [dep]}
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
    request["params"] = {"name": "board_create_card", "arguments": arguments}
    out = io.StringIO()
    serve_mcp_stdio(ctx.store, stdin=io.StringIO(json.dumps(request) + "\n"), stdout=out)
    created = json.loads(json.loads(out.getvalue())["result"]["content"][0]["text"])["card"]
    assert created["id"] == card_id


@when(parsers.parse('the human merges "{card_id}"'))
def when_merge(ctx: MergeCtx, card_id: str) -> None:
    ctx.runner.merge_card(card_id)


@when(parsers.parse('the human answers "{answer}" on card "{card_id}"'))
def when_answer(ctx: MergeCtx, answer: str, card_id: str) -> None:
    ctx.runner.unblock_card(card_id, note=answer)


@when(parsers.parse('the human blocks "{card_id}" while its conflict worker is busy'))
def when_block(ctx: MergeCtx, card_id: str) -> None:
    assert ctx.adapter.busy.wait(timeout=WAIT_SECONDS)
    ctx.runner.block_card(card_id, reason="stop")
    ctx.adapter.release.set()
    ctx.runner.wait_for(card_id, timeout=WAIT_SECONDS)


@when("the board restarts")
def when_restart(ctx: MergeCtx) -> None:
    ctx.store.reconcile_orphaned_runs()


@then(parsers.parse('card "{card_id}" settles as "{status}"'))
def then_settles(ctx: MergeCtx, card_id: str, status: str) -> None:
    def settled() -> bool:
        main = ctx.main / "app" / "a.txt"
        ctx.markers_seen |= "<<<<<<<" in main.read_text(encoding="utf-8")
        card = ctx.card(card_id)
        # A completed merge also has to have released its checkout.
        return card.status.value == status and (status != "done" or not card.active_checkout_path)

    wait_until(settled)
    if status == "blocked":
        ctx.runner.wait_for(card_id, timeout=WAIT_SECONDS)


@then(parsers.parse('card "{card_id}" has status "{status}"'))
def then_status(ctx: MergeCtx, card_id: str, status: str) -> None:
    assert ctx.card(card_id).status.value == status


@then(parsers.parse('the main file "{rel}" reads "{text}"'))
def then_main_reads(ctx: MergeCtx, rel: str, text: str) -> None:
    assert (ctx.main / rel).read_text(encoding="utf-8") == f"{text}\n"


@then(parsers.parse('card "{card_id}" has no checkout left'))
def then_no_checkout(ctx: MergeCtx, card_id: str) -> None:
    assert ctx.card(card_id).active_checkout_path == ""
    assert OvnfsManager().find_checkout_path(card_id, ctx.main) is None


@then(parsers.parse('the conflict worker ran on presets "{presets}" inside the checkout of "{card_id}"'))
def then_worker_presets(ctx: MergeCtx, presets: str, card_id: str) -> None:
    assert ctx.adapter.presets == presets.split(", ")
    assert all(cwd.endswith(OvnfsManager().checkout_name(card_id, ctx.main)) for cwd in ctx.adapter.cwds)


@then("the main folder never held a conflict marker")
def then_no_markers(ctx: MergeCtx) -> None:
    assert not ctx.markers_seen


@then("the second conflict prompt briefs both cards with read-only logs and no transcript")
def then_brief(ctx: MergeCtx) -> None:
    first, second = ctx.adapter.prompts
    assert "Conflict Handoff Brief" not in first
    assert "Conflict Handoff Brief" in second
    assert "app/a.txt" in second and "trust=medium" in second and "read-only" in second
    for card_id in ("HUG-1", "HUG-2"):
        assert f"Change of {card_id}" in second
        assert str(ctx.runner.logs_dir / card_id) in second
    assert "Mock Report" not in second


@then(
    parsers.parse(
        'card "{card_id}" asks an A or B question naming "{other}" and "{rel}" without conflict markers'
    )
)
def then_question(ctx: MergeCtx, card_id: str, other: str, rel: str) -> None:
    question = ctx.card(card_id).feedback_question or ""
    assert "A)" in question and "B)" in question
    assert other in question and rel in question
    assert "<<<<<<<" not in question and ">>>>>>>" not in question


@then(parsers.parse('the last conflict prompt carries the answer "{answer}"'))
def then_prompt_answer(ctx: MergeCtx, answer: str) -> None:
    assert f"Human decision: {answer}" in ctx.adapter.prompts[-1]


@then("no two applies overlapped")
def then_serialized(ctx: MergeCtx) -> None:
    kinds = [event.split()[0] for event in ctx.ovnfs.events()]
    assert kinds == ["apply-start", "apply-end"] * 2


@then(parsers.parse('merging "{card_id}" is refused'))
def then_refused(ctx: MergeCtx, card_id: str) -> None:
    with pytest.raises(ValueError, match="gates"):
        ctx.runner.merge_card(card_id)
    assert ctx.card(card_id).status == CardStatus.NEEDS_REVIEW
