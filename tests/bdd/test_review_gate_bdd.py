"""BDD steps for Review child-card triage, check_cmd, and reviewed-SHA lock."""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from conftest import WAIT_SECONDS, FakeOvnfs, wait_until
from pytest_bdd import given, parsers, scenarios, then, when

from hugin.adapters import MockAdapter, WorkerRunResult
from hugin.config import DecisionSettings, ReviewSettings, RuntimeSettings
from hugin.decision import DecisionChoice, DecisionClient, StaticDecisionClient
from hugin.models import Card, CardStatus, TrustLevel
from hugin.runner import WorkerRunner
from hugin.store import BoardStore, SimulatedClock
from hugin.workspaces import OvnfsManager

scenarios("../features/review_gate.feature")

CARD = "HUG-1"


class ScriptedAdapter(MockAdapter):
    name = "scripted"

    def __init__(self, *, diff_stat: str = "1 file changed, 5 insertions(+)") -> None:
        super().__init__(commit_sha="non-git")
        self.diff_stat = diff_stat

    def run_card(
        self,
        card: Card,
        *,
        cwd: str,
        prompt: str,
        resume: bool = False,
        on_spawn: Callable[[subprocess.Popen[str]], None] | None = None,
    ) -> WorkerRunResult:
        (Path(cwd) / f"{card.id}.txt").write_text("done\n", encoding="utf-8")
        res = super().run_card(card, cwd=cwd, prompt=prompt, resume=resume)
        res.diff_stat = self.diff_stat
        return res


@dataclass
class GateCtx:
    root: Path
    store: BoardStore
    adapter: ScriptedAdapter
    main: Path
    ovnfs: FakeOvnfs
    review: ReviewSettings = field(default_factory=ReviewSettings)
    decision_client: DecisionClient | None = None
    checkout: Path = Path()
    repo_rel: str = "."
    _runner: WorkerRunner | None = None

    @property
    def runner(self) -> WorkerRunner:
        if self._runner is None:
            self._runner = WorkerRunner(
                store=self.store,
                adapter=self.adapter,
                workspace_dir=self.main,
                logs_dir=self.root / "logs",
                settings=RuntimeSettings(
                    review=self.review,
                    decision=DecisionSettings(enabled=self.decision_client is not None),
                    session_poll_seconds=0.02,
                ),
                decision_client=self.decision_client,
            )
        return self._runner

    def card(self, card_id: str = CARD) -> Card:
        card = self.store.get_card(card_id)
        assert card is not None
        return card

    def review_children(self) -> list[Card]:
        return [c for c in self.store.list_cards() if c.review_of == CARD]


@pytest.fixture
def ctx(tmp_path: Path, fake_ovnfs: FakeOvnfs) -> Iterator[GateCtx]:
    main = tmp_path / "main"
    (main / "app").mkdir(parents=True)
    (main / "app" / "a.txt").write_text("base\n", encoding="utf-8")
    store = BoardStore(tmp_path / "board.sqlite", clock=SimulatedClock())
    yield GateCtx(root=tmp_path, store=store, adapter=ScriptedAdapter(), main=main, ovnfs=fake_ovnfs)


def _git(repo: Path, *args: str) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
    proc = subprocess.run(
        ["git", "-C", str(repo), *identity, *args], text=True, capture_output=True, check=True
    )
    return proc.stdout.strip()


def _commit(repo: Path, message: str) -> str:
    (repo / "change.txt").write_text(f"{message}\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "--short", "HEAD")


@given("the default review settings")
def given_default(ctx: GateCtx) -> None:
    assert ctx.review.mode == "on_demand"


@given(parsers.parse('automatic review mode with model "{model}"'))
def given_auto(ctx: GateCtx, model: str) -> None:
    ctx.review = ReviewSettings(mode="auto", models=[model])


@given(parsers.parse('the decision model chooses "{choice}" with confidence {conf:f}'))
def given_decision(ctx: GateCtx, choice: str, conf: float) -> None:
    ctx.decision_client = StaticDecisionClient(DecisionChoice(choice=choice, confidence=conf, reason="test"))


@given(parsers.parse('the check command "{command}"'))
def given_check(ctx: GateCtx, command: str) -> None:
    ctx.review = ReviewSettings(check_cmd=command)


@given(parsers.parse("a reviewed card whose checkout is {layout}"))
def given_reviewed(ctx: GateCtx, layout: str) -> None:
    ctx.repo_rel = "." if layout == "a git repository" else "svc"
    repo = ctx.main / ctx.repo_rel
    repo.mkdir(exist_ok=True)
    _git(repo, "init", "-q")
    _commit(repo, "base")
    ctx.store.create_card(card_id=CARD, title="Change", status=CardStatus.RUNNING)
    ctx.checkout = OvnfsManager().ensure_checkout(ctx.main, CARD)
    sha = _commit(ctx.checkout / ctx.repo_rel, "reviewed")
    ctx.store.set_active_workspace(CARD, checkout_path=str(ctx.checkout), provider="ovnfs")
    ctx.store.mark_needs_review(card_id=CARD, commit_sha=sha, test_cmd="gates", summary="done")


@given("another card ahead of it in the merge queue")
def given_queue(ctx: GateCtx) -> None:
    ctx.ovnfs.configure(apply_delay=0.5)
    ctx.store.create_card(card_id="HUG-2", title="Other", status=CardStatus.RUNNING)
    checkout = OvnfsManager().ensure_checkout(ctx.main, "HUG-2")
    (checkout / "other.txt").write_text("x\n", encoding="utf-8")
    ctx.store.set_active_workspace("HUG-2", checkout_path=str(checkout), provider="ovnfs")
    ctx.store.mark_needs_review(card_id="HUG-2", commit_sha="non-git", test_cmd="gates", summary="done")


def _ready(ctx: GateCtx, card_id: str, parent_id: str | None = None) -> None:
    ctx.store.create_card(card_id=card_id, title="Change", parent_id=parent_id, status=CardStatus.RUNNING)
    ctx.store.mark_needs_review(card_id=card_id, commit_sha="non-git", test_cmd="gates", summary="done")


@given("a top-level card ready for review")
def given_top(ctx: GateCtx) -> None:
    _ready(ctx, CARD)


@given("a sub-card ready for review with a human constraint")
def given_sub(ctx: GateCtx) -> None:
    ctx.store.create_card(card_id="HUG-9", title="Epic", status=CardStatus.RUNNING)
    _ready(ctx, CARD, parent_id="HUG-9")
    ctx.store.append_timeline(CARD, kind="human", actor="You", text="keep the API stable", trust=TrustLevel.HIGH)


@given(parsers.parse('automatic review mode with models "{first}" and "{second}"'))
def given_two_models(ctx: GateCtx, first: str, second: str) -> None:
    ctx.review = ReviewSettings(mode="auto", models=[first, second])


def _review(ctx: GateCtx, *, debate: bool = False) -> None:
    child = ctx.runner.spawn_review_child(CARD, debate=debate)
    ctx.runner.wait_for(child.id, timeout=WAIT_SECONDS)


@when("the human requests a Deep Review")
def when_deep_review(ctx: GateCtx) -> None:
    _review(ctx)


@when("the human starts a 2nd Model Debate")
def when_debate(ctx: GateCtx) -> None:
    _review(ctx, debate=True)


@when("a standalone external PR review card is created")
def when_standalone(ctx: GateCtx) -> None:
    ctx.store.create_card(card_id=CARD, title="Review external PR", inject_prompt="prompts/review.md")


@then("it has no parent and reviews no card")
def then_standalone(ctx: GateCtx) -> None:
    data = ctx.card().to_dict()
    assert (data["parent_id"], data["review_of"]) == (None, None)


@then("the review card is a sibling of the target and reviews it")
def then_sibling(ctx: GateCtx) -> None:
    [review] = ctx.review_children()
    assert (review.parent_id, review.to_dict()["review_of"]) == ("HUG-9", CARD)
    parents = {c.id: c.parent_id for c in ctx.store.list_cards()}
    assert all(parents[p] is None for p in parents.values() if p is not None)


@then("the review card is a child of the target and reviews it")
def then_child(ctx: GateCtx) -> None:
    [review] = ctx.review_children()
    assert (review.parent_id, review.review_of) == (CARD, CARD)


@then("the reviewer prompt carries the target's human constraint")
def then_prompt(ctx: GateCtx) -> None:
    [review] = ctx.review_children()
    prompt = ctx.runner._build_prompt(review, handoff=None, provider="mock", cwd=ctx.main)
    assert "keep the API stable" in prompt


@then(parsers.parse('the review cards use models "{models}"'))
def then_models(ctx: GateCtx, models: str) -> None:
    wait_until(lambda: not ctx.runner._active_runs)
    assert sorted(c.model_override for c in ctx.review_children()) == models.split(", ")


@then(parsers.parse('a 2nd Model Debate is refused because of "{reason}"'))
def then_debate_refused(ctx: GateCtx, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        ctx.runner.spawn_review_child(CARD, debate=True)
    assert not ctx.review_children()


@then("the root parent still accepts a second worker sub-card under a cap of 2")
def then_cap(ctx: GateCtx) -> None:
    ctx.store.create_card(title="More work", parent_id="HUG-9", max_siblings=2)
    with pytest.raises(ValueError, match="max_children_per_parent"):
        ctx.store.create_card(title="Too much", parent_id="HUG-9", max_siblings=2)


@when("the worker finishes its turn")
def when_turn(ctx: GateCtx) -> None:
    ctx.store.create_card(card_id=CARD, title="Scope the cache", status=CardStatus.RUNNING)
    assert ctx.runner.dispatch(CARD)
    wait_until(lambda: ctx.card().status == CardStatus.NEEDS_REVIEW and not ctx.runner._active_runs)


@when(parsers.parse('a "{preset}" preset worker finishes its turn with a diff'))
def when_preset_diff(ctx: GateCtx, preset: str) -> None:
    ctx.adapter.diff_stat = "2 files changed, 40 insertions(+)"
    ctx.store.create_card(card_id=CARD, title="Complex change", preset=preset, status=CardStatus.RUNNING)
    assert ctx.runner.dispatch(CARD)
    wait_until(lambda: ctx.card().status == CardStatus.NEEDS_REVIEW and not ctx.runner._active_runs)


@when(parsers.parse('a "{preset}" preset worker finishes its turn with a small diff'))
def when_preset_small_diff(ctx: GateCtx, preset: str) -> None:
    ctx.adapter.diff_stat = "1 file changed, 5 insertions(+)"
    ctx.store.create_card(card_id=CARD, title="Small change", preset=preset, status=CardStatus.RUNNING)
    assert ctx.runner.dispatch(CARD)
    wait_until(lambda: ctx.card().status == CardStatus.NEEDS_REVIEW and not ctx.runner._active_runs)


@when("the human blocks the card while the check runs")
def when_block(ctx: GateCtx) -> None:
    ctx.store.create_card(card_id=CARD, title="Slow check", status=CardStatus.RUNNING)
    assert ctx.runner.dispatch(CARD)
    wait_until(lambda: any(ctx.ovnfs.root.glob("checkouts/check-started")))
    ctx.runner.block_card(CARD, reason="stop")
    ctx.runner.wait_for(CARD, timeout=WAIT_SECONDS)


@when("the checkout gets another commit")
def when_commit(ctx: GateCtx) -> None:
    _commit(ctx.checkout / ctx.repo_rel, "drift")


@when("the checkout gets another commit while it waits")
def when_commit_queued(ctx: GateCtx) -> None:
    ctx.runner.merge_card("HUG-2")
    ctx.runner.merge_card(CARD)
    _commit(ctx.checkout / ctx.repo_rel, "drift")


@then(parsers.parse("the card needs review with {count:d} review child cards"))
def then_children(ctx: GateCtx, count: int) -> None:
    assert ctx.card().status == CardStatus.NEEDS_REVIEW
    assert len(ctx.review_children()) == count


@then(parsers.parse('the review child uses model "{model}" and isolation "{isolation}"'))
def then_child_model(ctx: GateCtx, model: str, isolation: str) -> None:
    children = ctx.review_children()
    assert len(children) == 1
    assert children[0].model_override == model
    assert children[0].isolation == isolation
    assert children[0].inject_prompt == "prompts/review.md"


@then(parsers.parse('the check report says "{text}"'))
def then_check_report(ctx: GateCtx, text: str) -> None:
    report = "\n".join(e.text for e in ctx.store.list_timeline(CARD) if e.actor == "Check Gate")
    assert text in report


@then(parsers.parse('merging is refused because of "{reason}"'))
def then_refused(ctx: GateCtx, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        ctx.runner.merge_card(CARD)


@then("merging succeeds")
def then_merges(ctx: GateCtx) -> None:
    ctx.runner.merge_card(CARD)
    wait_until(lambda: ctx.card().status == CardStatus.DONE)


@then("the card returns to review because HEAD moved")
def then_aborted(ctx: GateCtx) -> None:
    wait_until(lambda: ctx.card().status == CardStatus.NEEDS_REVIEW)
    assert any("HEAD moved" in e.text for e in ctx.store.list_timeline(CARD))


@then("the card stays blocked and the run ends")
def then_blocked(ctx: GateCtx) -> None:
    assert ctx.card().status == CardStatus.BLOCKED
    assert not ctx.runner._active_runs
