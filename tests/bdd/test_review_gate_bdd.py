"""BDD steps for the post-turn review gate and the reviewed-SHA lock."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from conftest import WAIT_SECONDS, FakeOvnfs, wait_until
from pytest_bdd import given, parsers, scenarios, then, when

from hugin.adapters import MockAdapter, WorkerRunResult
from hugin.config import ReviewSettings, RuntimeSettings
from hugin.models import Card, CardStatus
from hugin.runner import WorkerRunner
from hugin.store import BoardStore, SimulatedClock
from hugin.workspaces import OvnfsManager

scenarios("../features/review_gate.feature")

CARD = "HUG-1"
PROOF = "lookup() builds the key from the user id only"


def _answer(*findings: dict[str, object]) -> str:
    return f"report\n\n```json\n{json.dumps({'findings': list(findings)})}\n```"


def _finding(severity: str, *, preexisting: bool = False, proof: str = PROOF) -> dict[str, object]:
    return {
        "severity": severity,
        "preexisting": preexisting,
        "location": "app/a.txt:1",
        "title": "cache key drops the tenant",
        "proof": proof,
    }


class GatedAdapter(MockAdapter):
    """Worker turns leave a `turn-N` file behind; review passes replay scripted answers."""

    name = "scripted"

    def __init__(self, store: BoardStore) -> None:
        super().__init__(commit_sha="non-git")
        self.store = store
        self.answers: list[str] = [_answer()]
        self.submits_evidence = False
        self.prompts: list[str] = []
        self.reviews: list[str] = []

    def run_card(
        self,
        card: Card,
        *,
        cwd: str,
        prompt: str,
        resume: bool = False,
        on_spawn: Callable[[subprocess.Popen[str]], None] | None = None,
    ) -> WorkerRunResult:
        self.prompts.append(prompt)
        (Path(cwd) / f"turn-{len(self.prompts)}").write_text("done\n", encoding="utf-8")
        if self.submits_evidence:
            self.store.submit_evidence(
                card_id=card.id, commit_sha="non-git", test_cmd="gates", exit_code=0, summary="green"
            )
        return super().run_card(card, cwd=cwd, prompt=prompt, resume=resume)

    def run_review(
        self,
        card: Card,
        *,
        cwd: str,
        prompt: str,
        on_spawn: Callable[[subprocess.Popen[str]], None] | None = None,
    ) -> WorkerRunResult:
        self.reviews.append(prompt)
        # The last answer repeats.
        answer = self.answers[min(len(self.reviews), len(self.answers)) - 1]
        return WorkerRunResult(exit_code=0, commit_sha="", test_cmd="", summary="", full_stdout=answer)


@dataclass
class GateCtx:
    root: Path
    store: BoardStore
    adapter: GatedAdapter
    main: Path
    ovnfs: FakeOvnfs
    review: ReviewSettings = field(default_factory=ReviewSettings)
    checkout: Path = Path()
    repo_rel: str = "."
    _runner: WorkerRunner | None = None

    @property
    def runner(self) -> WorkerRunner:
        if self._runner is None:
            config_dir = self.root / "config"
            (config_dir / "prompts").mkdir(parents=True)
            (config_dir / "prompts" / "lens.md").write_text("# Database lens", encoding="utf-8")
            self._runner = WorkerRunner(
                store=self.store,
                adapter=self.adapter,
                workspace_dir=self.main,
                config_dir=config_dir,
                logs_dir=self.root / "logs",
                settings=RuntimeSettings(review=self.review, session_poll_seconds=0.02),
            )
        return self._runner

    def card(self, card_id: str = CARD) -> Card:
        card = self.store.get_card(card_id)
        assert card is not None
        return card

    def gate_report(self) -> str:
        return "\n".join(e.text for e in self.store.list_timeline(CARD) if e.actor == "Review Gate")


@pytest.fixture
def ctx(tmp_path: Path, fake_ovnfs: FakeOvnfs) -> Iterator[GateCtx]:
    main = tmp_path / "main"
    (main / "app").mkdir(parents=True)
    (main / "app" / "a.txt").write_text("base\n", encoding="utf-8")
    store = BoardStore(tmp_path / "board.sqlite", clock=SimulatedClock())
    yield GateCtx(root=tmp_path, store=store, adapter=GatedAdapter(store), main=main, ovnfs=fake_ovnfs)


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
    assert not ctx.review.active


@given("automatic review with no findings")
def given_clean(ctx: GateCtx) -> None:
    ctx.review = ReviewSettings(tier2_mode="auto")


@given(parsers.parse('automatic review that reports a "{severity}" finding once'))
def given_once(ctx: GateCtx, severity: str) -> None:
    ctx.review = ReviewSettings(tier2_mode="auto")
    ctx.adapter.answers = [_answer(_finding(severity)), _answer()]


@given(parsers.parse('automatic review that always reports a "{severity}" finding with {rounds:d} rounds'))
def given_always(ctx: GateCtx, severity: str, rounds: int) -> None:
    ctx.review = ReviewSettings(tier2_mode="auto", rounds=rounds)
    ctx.adapter.answers = [_answer(_finding(severity))]


@given("automatic review that reports only pre-existing and unproven findings")
def given_excluded(ctx: GateCtx) -> None:
    ctx.review = ReviewSettings(tier2_mode="auto")
    ctx.adapter.answers = [_answer(_finding("critical", preexisting=True), _finding("critical", proof=""))]


@given("automatic review that answers without findings json")
def given_unparseable(ctx: GateCtx) -> None:
    ctx.review = ReviewSettings(tier2_mode="auto")
    ctx.adapter.answers = ["looks fine to me"]


@given("automatic review with one extra lens and a summary skill")
def given_lens(ctx: GateCtx) -> None:
    ctx.review = ReviewSettings(
        tier2_mode="auto", tier2_lenses=["prompts/lens.md"], tier1_skill="prompts/lens.md"
    )


@given("the worker submits evidence during each turn")
def given_submits(ctx: GateCtx) -> None:
    ctx.adapter.submits_evidence = True


@given(parsers.parse('the check command "{command}" with {rounds:d} rounds'))
def given_check(ctx: GateCtx, command: str, rounds: int) -> None:
    ctx.review = ReviewSettings(check_cmd=command, rounds=rounds)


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


@when("the worker finishes its turn")
def when_turn(ctx: GateCtx) -> None:
    ctx.store.create_card(card_id=CARD, title="Scope the cache", status=CardStatus.RUNNING)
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


@then(parsers.parse("the card needs review after {turns:d} worker turns and {reviews:d} review passes"))
def then_counts(ctx: GateCtx, turns: int, reviews: int) -> None:
    assert ctx.card().status == CardStatus.NEEDS_REVIEW
    assert (len(ctx.adapter.prompts), len(ctx.adapter.reviews)) == (turns, reviews)


@then(parsers.parse('the gate report says "{text}"'))
def then_report(ctx: GateCtx, text: str) -> None:
    assert text in ctx.gate_report()


@then(parsers.parse('the fix turn was asked about "{text}"'))
def then_fix_prompt(ctx: GateCtx, text: str) -> None:
    assert text in ctx.adapter.prompts[-1]


@then(parsers.parse("the card used {rounds:d} fix rounds"))
def then_rounds(ctx: GateCtx, rounds: int) -> None:
    assert ctx.card().review_round == rounds


@then(parsers.parse('merging is refused because of "{reason}"'))
def then_refused(ctx: GateCtx, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        ctx.runner.merge_card(CARD)
    assert ctx.card().status == CardStatus.NEEDS_REVIEW
    assert not any(event.startswith("apply-start") for event in ctx.ovnfs.events())


@then("merging succeeds")
def then_merges(ctx: GateCtx) -> None:
    ctx.runner.merge_card(CARD)
    wait_until(lambda: ctx.card().status == CardStatus.DONE)


@then("the card stays blocked and the run ends")
def then_blocked(ctx: GateCtx) -> None:
    assert ctx.card().status == CardStatus.BLOCKED
    assert not ctx.runner._active_runs


@then("the card returns to review because HEAD moved")
def then_queue_refused(ctx: GateCtx) -> None:
    wait_until(lambda: ctx.card().status == CardStatus.NEEDS_REVIEW)
    assert any("HEAD moved" in e.text for e in ctx.store.list_timeline(CARD))
    assert ctx.card("HUG-2").status == CardStatus.DONE
