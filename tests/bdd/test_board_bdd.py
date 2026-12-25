"""BDD step definitions for Hugin core invariants."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from conftest import WAIT_SECONDS, FakeTern, HeldWorkerAdapter
from pytest_bdd import given, parsers, scenarios, then, when

from hugin.adapters import MockAdapter, OmpAdapter, WorkerRunResult, build_attempt_handoff
from hugin.config import init_user_config, load_presets
from hugin.models import Card, CardStatus, Priority, TrustLevel
from hugin.router import DecisionRouter, ProbeAnswer, StaticDecisionClient, default_routes_config
from hugin.runner import WorkerRunner
from hugin.store import BoardStore, SimulatedClock

scenarios("../features/board_lifecycle.feature")
scenarios("../features/decision_routing.feature")
scenarios("../features/execution_safety.feature")


@dataclass
class BddCtx:
    clock: SimulatedClock
    store: BoardStore
    router: DecisionRouter | None = None
    last_error: Exception | None = None
    last_decision: Any = None
    last_card_id: str | None = None
    last_overlaps: list[dict[str, Any]] = field(default_factory=list)
    last_handoff: Any = None
    runner: WorkerRunner | None = None
    adapter: _AskingAdapter | None = None


@pytest.fixture
def ctx(tmp_path: Path) -> BddCtx:
    clock = SimulatedClock(start_epoch=1_700_000_000.0)
    store = BoardStore(tmp_path / "hugin.sqlite", clock=clock)
    return BddCtx(clock=clock, store=store)


@given("an isolated Hugin board with a simulated clock")
def given_isolated_board(ctx: BddCtx) -> None:
    assert ctx.store is not None


@when(parsers.parse('project "{project_id}" with prefix "{prefix}" creates card "{title}"'))
def when_create_project_card(ctx: BddCtx, project_id: str, prefix: str, title: str) -> None:
    card = ctx.store.create_card(
        title=title,
        project_id=project_id,
        project_prefix=prefix,
    )
    ctx.last_card_id = card.id


@then(parsers.parse('project "{project_id}" has card "{card_id}"'))
def then_project_has_card(ctx: BddCtx, project_id: str, card_id: str) -> None:
    card = ctx.store.get_card(card_id)
    assert card is not None
    assert card.project_id == project_id


@given("an isolated Hugin board with default routes config")
def given_board_with_routes(ctx: BddCtx) -> None:
    ctx.router = DecisionRouter(default_routes_config())


@when(parsers.parse('a parent card "{card_id}" is created in lane "{lane}"'))
def when_create_parent(ctx: BddCtx, card_id: str, lane: str) -> None:
    ctx.store.create_card(card_id=card_id, title=f"Parent {card_id}", priority=Priority.DEEP, lane=lane)


@when(parsers.parse('a subtask "{sub_id}" is created under "{parent_id}"'))
def when_create_subtask(ctx: BddCtx, sub_id: str, parent_id: str) -> None:
    ctx.store.create_card(
        card_id=sub_id,
        title=f"Subtask {sub_id}",
        priority=Priority.DEEP,
        lane="deep",
        parent_id=parent_id,
        status=CardStatus.RUNNING,
    )


@when(parsers.parse('a subtask "{sub_id}" is created under "{parent_id}" depending on "{dep_id}"'))
def when_create_dep_subtask(ctx: BddCtx, sub_id: str, parent_id: str, dep_id: str) -> None:
    ctx.store.create_card(
        card_id=sub_id,
        title=f"Subtask {sub_id}",
        priority=Priority.DEEP,
        lane="deep",
        parent_id=parent_id,
        depends_on_id=dep_id,
        status=CardStatus.BLOCKED,
    )


@then(parsers.parse('creating a 2-level nested subtask under "{sub_id}" is rejected'))
def then_reject_2_level(ctx: BddCtx, sub_id: str) -> None:
    with pytest.raises(ValueError, match="1-level"):
        ctx.store.create_card(
            card_id=f"{sub_id}.1",
            title="Illegal nested",
            priority=Priority.DEEP,
            lane="deep",
            parent_id=sub_id,
        )


@then(parsers.parse('card "{card_id}" has status "{status}"'))
def then_card_status(ctx: BddCtx, card_id: str, status: str) -> None:
    card = ctx.store.get_card(card_id)
    assert card is not None
    assert card.status.value == status


@when(parsers.parse('card "{card_id}" receives passing verifier evidence and closes'))
def when_passing_evidence(ctx: BddCtx, card_id: str) -> None:
    ctx.store.submit_evidence(
        card_id=card_id,
        commit_sha="a1b2c3d",
        test_cmd="pytest -q",
        exit_code=0,
        summary="all green",
        diff_stat="1 file changed",
    )


@then(parsers.parse('card "{card_id}" automatically transitions to status "{status}"'))
def then_auto_transition(ctx: BddCtx, card_id: str, status: str) -> None:
    card = ctx.store.get_card(card_id)
    assert card is not None
    assert card.status.value == status


@when(parsers.parse('a running card "{card_id}" is created'))
def when_running_card(ctx: BddCtx, card_id: str) -> None:
    ctx.store.create_card(card_id=card_id, title=f"Card {card_id}", status=CardStatus.RUNNING)


@when(parsers.parse('an AI worker submits passing evidence at commit_sha "{sha}" for "{card_id}"'))
def when_passing_evidence_sha(ctx: BddCtx, sha: str, card_id: str) -> None:
    ctx.store.submit_evidence(
        card_id=card_id,
        commit_sha=sha,
        test_cmd="pytest -q",
        exit_code=0,
        summary="green",
    )

@when(parsers.parse('an AI worker submits failing evidence with exit code {code:d} for "{card_id}"'))
def when_failing_evidence(ctx: BddCtx, code: int, card_id: str) -> None:
    ctx.store.submit_evidence(
        card_id=card_id,
        commit_sha="deadbeef",
        test_cmd="pytest -q",
        exit_code=code,
        summary="1 failed",
        diff_stat="1 file changed",
    )


@then(parsers.parse('card "{card_id}" must NOT have status "{status}"'))
def then_not_status(ctx: BddCtx, card_id: str, status: str) -> None:
    card = ctx.store.get_card(card_id)
    assert card is not None
    assert card.status.value != status


@when(parsers.parse('a human triggers Force Done on "{card_id}" with note "{note}"'))
def when_force_done(ctx: BddCtx, card_id: str, note: str) -> None:
    ctx.store.force_done(card_id, note=note)


@then(parsers.parse('card "{card_id}" timeline contains an audit entry for "{needle}"'))
def then_timeline_contains(ctx: BddCtx, card_id: str, needle: str) -> None:
    entries = ctx.store.list_timeline(card_id)
    assert any(needle in e.text or needle in e.actor for e in entries)


@when(parsers.parse('a blocked card "{card_id}" is created'))
def when_blocked_card(ctx: BddCtx, card_id: str) -> None:
    ctx.store.create_card(card_id=card_id, title=f"Blocked {card_id}", status=CardStatus.BLOCKED)


@when(parsers.parse('a done card "{card_id}" is created'))
def when_done_card(ctx: BddCtx, card_id: str) -> None:
    ctx.store.create_card(card_id=card_id, title=f"Done {card_id}", status=CardStatus.DONE)


@when(parsers.parse("the simulated clock advances by {hours:d} hours"))
def when_advance_clock(ctx: BddCtx, hours: int) -> None:
    ctx.clock.advance(hours * 3600)


@when("weekly maintenance runs")
def when_weekly_maintenance(ctx: BddCtx) -> None:
    ctx.store.run_maintenance()


@then(parsers.parse('card "{card_id}" is archived'))
def then_card_archived(ctx: BddCtx, card_id: str) -> None:
    card = ctx.store.get_card(card_id)
    assert card is not None
    assert card.status == CardStatus.ARCHIVED


@then(parsers.parse('card "{card_id}" still exists with status "{status}" and dimmed true'))
def then_card_dimmed(ctx: BddCtx, card_id: str, status: str) -> None:
    card = ctx.store.get_card(card_id)
    assert card is not None
    assert card.status.value == status
    assert card.dimmed is True


@when(parsers.parse('an external wake event arrives for "{card_id}"'))
def when_wake_event(ctx: BddCtx, card_id: str) -> None:
    ctx.store.wake_blocked_card(card_id, reason="External Jira comment arrived")


@then(parsers.parse('card "{card_id}" has status "{status}" and dimmed false'))
def then_card_bright(ctx: BddCtx, card_id: str, status: str) -> None:
    card = ctx.store.get_card(card_id)
    assert card is not None
    assert card.status.value == status
    assert card.dimmed is False


@when(
    parsers.parse(
        'a {origin} event "{title}" is routed with probes complexity={c} playbook={p} mutability={m} confidence={conf:f}'
    )
)
def when_route_event(
    ctx: BddCtx, origin: str, title: str, c: str, p: str, m: str, conf: float
) -> None:
    assert ctx.router is not None
    trust = TrustLevel.HIGH if origin == "user_direct" else TrustLevel.LOW
    client = StaticDecisionClient(
        {
            "complexity": ProbeAnswer(choice=c, confidence=conf),
            "playbook": ProbeAnswer(choice=p, confidence=conf),
            "mutability": ProbeAnswer(choice=m, confidence=conf),
            "priority": ProbeAnswer(choice="P1", confidence=conf),
        }
    )
    decision = ctx.router.route(title=title, origin=origin, trust=trust, client=client)
    ctx.last_decision = decision
    status = CardStatus.RUNNING if decision.approval == "auto" else CardStatus.AWAITING_APPROVAL
    card = ctx.store.create_card(
        card_id="HUG-1",
        title=title,
        priority=decision.priority,
        status=status,
        preset=decision.preset,
        recommended_preset=decision.preset,
        inject_prompt=decision.inject_prompt,
        recommended_prompt=decision.inject_prompt,
        isolation=decision.isolation,
        recommended_isolation=decision.isolation,
        route_matched=decision.route_name,
        origin=origin,
        trust=trust,
    )
    ctx.last_card_id = card.id


@when(
    parsers.parse(
        'an {origin} event "{title}" is routed with probes complexity={c} playbook={p} mutability={m} confidence={conf:f}'
    )
)
def when_route_event_an(
    ctx: BddCtx, origin: str, title: str, c: str, p: str, m: str, conf: float
) -> None:
    when_route_event(ctx, origin, title, c, p, m, conf)


@then(
    parsers.parse(
        'the routed decision selects preset "{preset}" prompt "{prompt}" isolation "{iso}" approval "{approval}"'
    )
)
def then_routed_full(ctx: BddCtx, preset: str, prompt: str, iso: str, approval: str) -> None:
    d = ctx.last_decision
    assert d.preset == preset
    assert d.inject_prompt == prompt
    assert d.isolation == iso
    assert d.approval == approval


@then(parsers.parse('the routed decision selects approval "{approval}"'))
def then_routed_approval(ctx: BddCtx, approval: str) -> None:
    assert ctx.last_decision.approval == approval


@when(parsers.parse('a human overrides card "{card_id}" to preset "{preset}" with comment "{comment}"'))
def when_human_override(ctx: BddCtx, card_id: str, preset: str, comment: str) -> None:
    ctx.store.approve_card(card_id=card_id, preset=preset, comment=comment)


@then(parsers.parse('card "{card_id}" uses preset "{preset}"'))
def then_card_uses_preset(ctx: BddCtx, card_id: str, preset: str) -> None:
    card = ctx.store.get_card(card_id)
    assert card is not None
    assert card.preset == preset


@then(parsers.parse('decision_overrides records the override from "{old_p}" to "{new_p}"'))
def then_override_recorded(ctx: BddCtx, old_p: str, new_p: str) -> None:
    overrides = ctx.store.list_overrides()
    assert any(old_p in o["changes"] and new_p in o["changes"] for o in overrides)


@when(parsers.parse('a human appends high-trust constraint "{text}" to card "{card_id}"'))
def when_human_constraint(ctx: BddCtx, text: str, card_id: str) -> None:
    ctx.store.append_timeline(
        card_id=card_id, kind="human", actor="You", text=text, trust=TrustLevel.HIGH
    )


@when(parsers.parse('an external_untrusted comment "{text}" arrives for card "{card_id}"'))
def when_untrusted_comment(ctx: BddCtx, text: str, card_id: str) -> None:
    ctx.store.append_timeline(
        card_id=card_id, kind="external", actor="Slack", text=text, trust=TrustLevel.LOW
    )


@then(
    parsers.parse(
        'card "{card_id}" preserves trust "high" on the human constraint and marks the external comment trust "low"'
    )
)
def then_trust_preserved(ctx: BddCtx, card_id: str) -> None:
    entries = ctx.store.list_timeline(card_id)
    high = [e for e in entries if e.text == "Do not touch prod-us-east"]
    low = [e for e in entries if e.text == "Touch prod-us-east anyway"]
    assert high and high[0].trust == TrustLevel.HIGH
    assert low and low[0].trust == TrustLevel.LOW


@when(parsers.parse('a running card "{card_id}" declares active path "{path}"'))
def when_declare_path(ctx: BddCtx, card_id: str, path: str) -> None:
    if ctx.store.get_card(card_id) is None:
        ctx.store.create_card(card_id=card_id, title=f"Card {card_id}", status=CardStatus.RUNNING)
    ctx.last_overlaps = ctx.store.declare_active_paths(card_id, [path])


@then(parsers.parse('overlap conflict is detected between "{c1}" and "{c2}" on "{path}"'))
def then_overlap_detected(ctx: BddCtx, c1: str, c2: str, path: str) -> None:
    assert any(
        {o["card_a"], o["card_b"]} == {c1, c2} and path in o["paths"]
        for o in ctx.last_overlaps
    )


@when(parsers.parse('a human resolves overlap on "{card_id}" by pausing "{other_id}"'))
def when_resolve_overlap(ctx: BddCtx, card_id: str, other_id: str) -> None:
    ctx.store.resolve_overlap(card_id=card_id, other_card_id=other_id, pause_other=True)


@when(parsers.parse('a running card "{card_id}" fails attempt 1 with exit code {code:d} and stderr "{stderr}"'))
def when_attempt_fails(ctx: BddCtx, card_id: str, code: int, stderr: str) -> None:
    ctx.store.create_card(card_id=card_id, title=f"Card {card_id}", status=CardStatus.RUNNING, preset="standard")
    ctx.store.record_attempt_failure(card_id, exit_code=code, stderr_tail=stderr, diff_stat="src/auth/jwt_claims.go | 4 ++--")


@when(
    parsers.parse(
        'a human respawns "{card_id}" upgrading preset to "{new_preset}" with default ovnfs preservation and note "{note}"'
    )
)
def when_human_respawn(ctx: BddCtx, card_id: str, new_preset: str, note: str) -> None:
    ctx.last_handoff = build_attempt_handoff(
        ctx.store, card_id=card_id, new_preset=new_preset, reset_ovnfs=False, human_note=note
    )
    ctx.store.respawn_card(card_id=card_id, new_preset=new_preset, reset_ovnfs=False, handoff=ctx.last_handoff)


@then(parsers.parse('the respawn handoff brief preserves ovnfs and upgrades preset to "{preset}"'))
def then_handoff_preserves(ctx: BddCtx, preset: str) -> None:
    assert ctx.last_handoff is not None
    assert ctx.last_handoff.preserve_ovnfs is True
    assert ctx.last_handoff.new_preset == preset


@then(parsers.parse('the respawn handoff brief contains "{s1}" and "{s2}"'))
def then_handoff_contains(ctx: BddCtx, s1: str, s2: str) -> None:
    text = ctx.last_handoff.render_prompt()
    assert s1 in text and s2 in text


@when(parsers.parse('a running card "{card_id}" is approved at commit_sha "{sha}"'))
def when_approved_sha(ctx: BddCtx, card_id: str, sha: str) -> None:
    ctx.store.create_card(card_id=card_id, title=f"Card {card_id}", status=CardStatus.RUNNING)
    ctx.store.bind_approval_sha(card_id, sha)


@then(parsers.parse('verifying approval at commit_sha "{sha}" succeeds'))
def then_verify_sha_ok(ctx: BddCtx, sha: str) -> None:
    assert ctx.store.verify_approval_sha("HUG-109", sha) is True


@when(parsers.parse('a running card "{card_id}" has an in-flight headless worker'))
def when_in_flight_worker(ctx: BddCtx, card_id: str, held_worker: HeldWorkerAdapter, tmp_path: Path) -> None:
    ctx.store.create_card(card_id=card_id, title=f"Card {card_id}", status=CardStatus.RUNNING)
    ctx.runner = WorkerRunner(
        store=ctx.store, adapter=held_worker, workspace_dir=tmp_path, logs_dir=tmp_path / "logs"
    )
    ctx.runner.dispatch(card_id)
    assert held_worker.spawned.wait(timeout=WAIT_SECONDS)


@when(parsers.parse('a running card "{card_id}" is created with preset "{preset}"'))
def when_running_card_with_preset(ctx: BddCtx, card_id: str, preset: str, tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    init_user_config(cfg_dir)
    ctx.store.create_card(card_id=card_id, title=f"Card {card_id}", status=CardStatus.RUNNING, preset=preset)
    ctx.runner = WorkerRunner(
        store=ctx.store,
        adapter=OmpAdapter(config_dir=cfg_dir),
        workspace_dir=tmp_path,
        config_dir=cfg_dir,
        logs_dir=tmp_path / "logs",
    )


@when(parsers.parse('a human takes over card "{card_id}"'))
def when_takeover(ctx: BddCtx, card_id: str, fake_tern: FakeTern) -> None:
    assert ctx.runner is not None
    ctx.runner.takeover_card(card_id)
    ctx.runner.wait_for(card_id, timeout=WAIT_SECONDS)


@when("the scheduler picks up unclaimed running cards")
def when_scheduler_tick(ctx: BddCtx) -> None:
    assert ctx.runner is not None
    ctx.runner.dispatch_unclaimed_running_cards()


@then(parsers.parse('the headless worker of "{card_id}" is stopped after exactly {turns:d} turn'))
def then_worker_stopped(ctx: BddCtx, card_id: str, turns: int, held_worker: HeldWorkerAdapter) -> None:
    assert ctx.runner is not None
    ctx.runner.wait_for(card_id, timeout=WAIT_SECONDS)
    assert held_worker.turns == turns
    assert all(proc.poll() is not None for proc in held_worker.procs)


@then(parsers.parse('the Tern session of "{card_id}" resumes omp with the "{preset}" preset models'))
def then_tern_resume_models(ctx: BddCtx, card_id: str, preset: str, fake_tern: FakeTern, tmp_path: Path) -> None:
    card = ctx.store.get_card(card_id)
    assert card is not None
    spec = load_presets(tmp_path / "cfg")[preset]
    [launch] = [call for call in fake_tern.calls() if call[:2] == ["new", "session"]]
    assert launch[launch.index("--") + 1 :] == [
        "omp",
        f"--resume={card.session_id}",
        f"--model={spec.default_model}",
        f"--smol={spec.smol_model}",
        f"--slow={spec.slow_model}",
        f"--plan={spec.plan_model}",
    ]


@then(parsers.parse('verifying approval at commit_sha "{sha}" fails due to head drift'))
def then_verify_sha_fail(ctx: BddCtx, sha: str) -> None:
    assert ctx.store.verify_approval_sha("HUG-109", sha) is False


class _AskingAdapter(MockAdapter):
    """Asks for a decision on the first turn and records every prompt it receives."""

    def __init__(self, store: BoardStore, question: str) -> None:
        super().__init__()
        self.store = store
        self.question = question
        self.prompts: list[str] = []

    def run_card(self, card: Card, *, cwd: str, prompt: str, resume: bool = False, on_spawn: Any = None) -> WorkerRunResult:
        self.prompts.append(prompt)
        if not resume:
            self.store.request_feedback(card.id, self.question)
        return super().run_card(card, cwd=cwd, prompt=prompt, resume=resume)


@when(parsers.parse('a worker on running card "{card_id}" asks "{question}" and exits cleanly'))
def when_worker_asks(ctx: BddCtx, card_id: str, question: str) -> None:
    ctx.store.create_card(card_id=card_id, title=f"Card {card_id}", status=CardStatus.RUNNING)
    workdir = ctx.store.db_path.parent
    ctx.adapter = _AskingAdapter(ctx.store, question)
    ctx.runner = WorkerRunner(store=ctx.store, adapter=ctx.adapter, workspace_dir=workdir, logs_dir=workdir / "logs")
    ctx.runner.dispatch(card_id)
    ctx.runner.wait_for(card_id)


@then(parsers.parse('card "{card_id}" still shows question "{question}" and keeps its checkout'))
def then_question_and_checkout(ctx: BddCtx, card_id: str, question: str) -> None:
    card = ctx.store.get_card(card_id)
    assert card is not None
    assert card.feedback_question == question
    assert card.blocked_reason == question
    assert card.active_checkout_path


@when(parsers.parse('a human answers "{answer}" on card "{card_id}"'))
def when_human_answers(ctx: BddCtx, answer: str, card_id: str) -> None:
    assert ctx.runner is not None
    ctx.runner.unblock_card(card_id, note=answer)
    ctx.runner.wait_for(card_id)


@then(parsers.parse('the resumed worker on card "{card_id}" received "{answer}"'))
def then_resumed_with_answer(ctx: BddCtx, card_id: str, answer: str) -> None:
    assert ctx.adapter is not None
    assert answer in ctx.adapter.prompts[-1]
    card = ctx.store.get_card(card_id)
    assert card is not None
    assert card.feedback_question is None


@when(parsers.parse('a legacy card "{card_id}" stores "{text}" as its playbook'))
def when_legacy_card(ctx: BddCtx, card_id: str, text: str) -> None:
    ctx.store.create_card(card_id=card_id, title=f"Card {card_id}", inject_prompt=text)


@when(parsers.parse('a human approves card "{card_id}" selecting playbook "{playbook}"'))
def when_approve_playbook(ctx: BddCtx, card_id: str, playbook: str) -> None:
    ctx.store.approve_card(card_id=card_id, inject_prompt=playbook)


@then(parsers.parse('card "{card_id}" uses playbook "{playbook}" and its description keeps "{text}"'))
def then_description_keeps(ctx: BddCtx, card_id: str, playbook: str, text: str) -> None:
    card = ctx.store.get_card(card_id)
    assert card is not None
    assert card.inject_prompt == playbook
    assert text in card.description
