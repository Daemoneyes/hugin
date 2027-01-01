"""BDD step definitions for task orchestration, fan-in dependencies, trust boundaries, and decisions."""

from __future__ import annotations

import io
import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from conftest import ConflictWorkerAdapter, FakeOvnfs, wait_until
from pytest_bdd import given, parsers, scenarios, then, when

from hugin.config import RuntimeSettings, WorkspaceProviderSpec, WorkspacesConfig
from hugin.mcp_server import serve_mcp_stdio
from hugin.models import (
    CARD_ID_ENV,
    TAKEOVER_ENV,
    Card,
    CardStatus,
    DecisionItem,
    Priority,
    TrustLevel,
)
from hugin.report import result_view
from hugin.runner import WorkerRunner
from hugin.server import DASHBOARD_HTML
from hugin.store import BoardStore, SimulatedClock
from hugin.workspaces import OvnfsManager, WorkspaceManager

scenarios("../features/task_orchestration.feature")


@dataclass
class OrchCtx:
    clock: SimulatedClock
    store: BoardStore
    tmp_path: Path
    main: Path
    ovnfs: FakeOvnfs
    runner: WorkerRunner | None = None
    adapter: ConflictWorkerAdapter | None = None
    mcp_env: dict[str, str] = field(default_factory=dict)
    last_created: Card | None = None
    last_prompt: str = ""
    last_host_child: Card | None = None

    def card(self, card_id: str) -> Card:
        card = self.store.get_card(card_id)
        assert card is not None
        return card


def _call_mcp(
    store: BoardStore,
    tool: str,
    arguments: dict[str, Any],
    *,
    monkeypatch: pytest.MonkeyPatch,
    card_id_env: str | None = None,
) -> dict[str, Any]:
    if card_id_env is None:
        monkeypatch.delenv(CARD_ID_ENV, raising=False)
    else:
        monkeypatch.setenv(CARD_ID_ENV, card_id_env)
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    out = io.StringIO()
    serve_mcp_stdio(store, stdin=io.StringIO(json.dumps(req) + "\n"), stdout=out)
    data: dict[str, Any] = json.loads(out.getvalue())
    return data


@pytest.fixture
def ctx(tmp_path: Path, fake_ovnfs: FakeOvnfs) -> Iterator[OrchCtx]:
    clock = SimulatedClock(start_epoch=1_700_000_000.0)
    main = tmp_path / "main"
    (main / "app").mkdir(parents=True)
    (main / "app" / "a.txt").write_text("base\n", encoding="utf-8")
    store = BoardStore(tmp_path / "hugin.sqlite", clock=clock)
    ctx_obj = OrchCtx(clock=clock, store=store, tmp_path=tmp_path, main=main, ovnfs=fake_ovnfs)
    yield ctx_obj
    if ctx_obj.adapter is not None:
        ctx_obj.adapter.release.set()


def _parse_decision_table(datatable: list[list[str]]) -> list[dict[str, Any]]:
    headers = datatable[0]
    items: list[dict[str, Any]] = []
    for row in datatable[1:]:
        raw: dict[str, Any] = dict(zip(headers, row, strict=True))
        raw["needs_human_ack"] = str(raw["needs_human_ack"]).strip().lower() == "true"
        items.append(raw)
    return items


@given("an isolated Hugin board with a simulated clock")
def given_isolated(ctx: OrchCtx) -> None:
    assert ctx.store is not None


@given("an isolated Hugin board with a simulated clock and no isolated workspace provider")
def given_no_isolated(ctx: OrchCtx) -> None:
    ctx.runner = None


@given("a board whose cards work in ovnfs checkouts of one main folder")
def given_ovnfs_board(ctx: OrchCtx) -> None:
    adapter = ConflictWorkerAdapter(ctx.store, script=[], resolved_text="one and two\n")
    ctx.adapter = adapter
    ctx.runner = WorkerRunner(store=ctx.store, adapter=adapter, workspace_dir=ctx.main, logs_dir=ctx.tmp_path / "logs")


@when(parsers.parse('a running ephemeral card "{card_id}" is created with playbook "{playbook}"'))
def when_running_ephemeral(ctx: OrchCtx, card_id: str, playbook: str) -> None:
    ctx.store.create_card(
        card_id=card_id,
        title=f"Card {card_id}",
        status=CardStatus.RUNNING,
        isolation="ovnfs_ephemeral",
        inject_prompt=playbook,
    )


@when(parsers.parse('a running card "{card_id}" is created with isolation "{isolation}"'))
def when_running_isolation(ctx: OrchCtx, card_id: str, isolation: str) -> None:
    ctx.store.create_card(
        card_id=card_id,
        title=f"Card {card_id}",
        status=CardStatus.RUNNING,
        isolation=isolation,
    )


@when(parsers.parse('a running card "{card_id}" is created with isolation "{isolation}" and active checkout'))
def when_running_with_checkout(ctx: OrchCtx, card_id: str, isolation: str) -> None:
    ctx.store.create_card(card_id=card_id, title=f"Card {card_id}", status=CardStatus.RUNNING, isolation=isolation)
    ctx.store.set_active_workspace(card_id, checkout_path=str(ctx.tmp_path / "co" / card_id), provider="ovnfs")


@when(parsers.parse('a running card "{card_id}" is created'))
def when_running_card(ctx: OrchCtx, card_id: str) -> None:
    ctx.store.create_card(card_id=card_id, title=f"Card {card_id}", status=CardStatus.RUNNING)


@when(parsers.parse('an AI worker submits passing evidence for "{card_id}" with decision:'))
def when_submit_with_decision(ctx: OrchCtx, card_id: str, datatable: list[list[str]]) -> None:
    ctx.store.submit_evidence(
        card_id=card_id,
        commit_sha="a1b2c3d",
        test_cmd="uv run pytest tests/bdd -q",
        exit_code=0,
        summary="All gates pass",
        diff_stat="src/hugin/store.py | 12 +++++++++---",
        decisions=_parse_decision_table(datatable),
    )


@when(parsers.parse('an AI worker submits passing evidence at commit_sha "{sha}" for "{card_id}"'))
def when_submit_sha(ctx: OrchCtx, sha: str, card_id: str) -> None:
    ctx.store.submit_evidence(
        card_id=card_id,
        commit_sha=sha,
        test_cmd="pytest -q",
        exit_code=0,
        summary="Done research",
    )


@then(parsers.parse('card "{card_id}" has status "{status}"'))
def then_card_status(ctx: OrchCtx, card_id: str, status: str) -> None:
    assert ctx.card(card_id).status.value == status


@then(parsers.parse('card "{card_id}" remains "{status}"'))
def then_card_remains(ctx: OrchCtx, card_id: str, status: str) -> None:
    assert ctx.card(card_id).status.value == status


@then(parsers.parse('card "{card_id}" is never automatically marked "{status}"'))
def then_never_auto(ctx: OrchCtx, card_id: str, status: str) -> None:
    assert ctx.card(card_id).status.value != status


@then(parsers.parse('the result view for "{card_id}" includes decision "{choice}"'))
def then_result_view_decision(ctx: OrchCtx, card_id: str, choice: str) -> None:
    view = result_view(ctx.card(card_id))
    assert view is not None
    assert any(d["choice"] == choice for d in view["decisions"])


@then("the dashboard renders decisions before diff changes")
def then_dashboard_order() -> None:
    assert "Decisions &amp; Tradeoffs" in DASHBOARD_HTML
    assert DASHBOARD_HTML.index("Decisions &amp; Tradeoffs") < DASHBOARD_HTML.index("res.diff_stat")


@then(parsers.parse('card "{card_id}" has a sticky decision ack hold'))
def then_sticky_hold(ctx: OrchCtx, card_id: str) -> None:
    assert ctx.card(card_id).decision_ack_required is True


@then(parsers.parse('resubmitting passing evidence without ack flags for "{card_id}" keeps it in "{status}"'))
def then_resubmit_stays_held(ctx: OrchCtx, card_id: str, status: str) -> None:
    ctx.store.submit_evidence(
        card_id=card_id,
        commit_sha="nextsha",
        test_cmd="pytest -q",
        exit_code=0,
        summary="resubmitted without ack flag",
        decisions=[],
    )
    assert ctx.card(card_id).status.value == status
    assert ctx.card(card_id).decision_ack_required is True


@then(parsers.parse('card "{card_id}" timeline notes that human acknowledgment is required'))
def then_timeline_ack(ctx: OrchCtx, card_id: str) -> None:
    entries = ctx.store.list_timeline(card_id)
    assert any("acknowledgment" in e.text.lower() or "ack" in e.text.lower() for e in entries)


@then(parsers.parse('submitting evidence with a string needs_human_ack "{val}" for "{card_id}" is rejected'))
def then_reject_string_bool(ctx: OrchCtx, val: str, card_id: str) -> None:
    with pytest.raises(ValueError, match="needs_human_ack"):
        ctx.store.submit_evidence(
            card_id=card_id,
            commit_sha="abc",
            test_cmd="pytest",
            exit_code=0,
            summary="bad bool",
            decisions=[
                {
                    "category": "assumption",
                    "choice": "x",
                    "alternatives": "y",
                    "reason": "z",
                    "risk": "r",
                    "needs_human_ack": val,
                }
            ],
        )


@then(parsers.parse('submitting evidence with an unknown decision field for "{card_id}" is rejected'))
def then_reject_unknown_field(ctx: OrchCtx, card_id: str) -> None:
    with pytest.raises(ValueError, match="unknown"):
        ctx.store.submit_evidence(
            card_id=card_id,
            commit_sha="abc",
            test_cmd="pytest",
            exit_code=0,
            summary="unknown key",
            decisions=[
                {
                    "category": "assumption",
                    "choice": "x",
                    "alternatives": "y",
                    "reason": "z",
                    "risk": "r",
                    "needs_human_ack": False,
                    "bogus": "nope",
                }
            ],
        )


@given(parsers.parse('two reviewed cards "{c1}" and "{c2}" rewriting "{rel}" with recorded decisions'))
def given_two_with_decisions(ctx: OrchCtx, c1: str, c2: str, rel: str) -> None:
    for cid, text, choice in ((c1, "from one", "Approach A"), (c2, "from two", "Approach B")):
        ctx.store.create_card(card_id=cid, title=f"Change {cid}", status=CardStatus.RUNNING)
        co = OvnfsManager().ensure_checkout(ctx.main, cid)
        (co / rel).write_text(f"{text}\n", encoding="utf-8")
        ctx.store.set_active_workspace(cid, checkout_path=str(co), provider="ovnfs")
        ctx.store.submit_evidence(
            card_id=cid,
            commit_sha="sha-" + cid,
            test_cmd="gates",
            exit_code=0,
            summary=f"did {cid}",
            decisions=[
                DecisionItem(
                    category="behavior_boundary",
                    choice=choice,
                    alternatives="Other approach",
                    reason=f"Reason for {cid}",
                    risk="Overlap risk",
                    needs_human_ack=False,
                )
            ],
        )


@given("the conflict worker submits an ack-required decision while resolving")
def given_conflict_ack(ctx: OrchCtx) -> None:
    assert ctx.adapter is not None
    orig = ctx.adapter.run_card

    def _run_with_ack(card: Card, *, cwd: str, prompt: str, resume: bool = False, on_spawn: Any = None) -> Any:
        if card.status == CardStatus.RESOLVING_CONFLICT:
            ctx.store.submit_evidence(
                card_id=card.id,
                commit_sha="resolved-sha",
                test_cmd="gates",
                exit_code=0,
                summary="resolved with contract change",
                decisions=[
                    {
                        "category": "contract_change",
                        "choice": "Changed API signature during conflict fix",
                        "alternatives": "Keep old signature",
                        "reason": "Reconcile both edits",
                        "risk": "Callers must update",
                        "needs_human_ack": True,
                    }
                ],
            )
            return orig(card, cwd=cwd, prompt=prompt, resume=resume, on_spawn=on_spawn)
        return orig(card, cwd=cwd, prompt=prompt, resume=resume, on_spawn=on_spawn)

    ctx.adapter.script.append("resolve")
    ctx.adapter.run_card = _run_with_ack  # type: ignore[method-assign]


@given(parsers.parse('the conflict worker will "{actions}"'))
def given_conflict_script(ctx: OrchCtx, actions: str) -> None:
    assert ctx.adapter is not None
    ctx.adapter.script.extend(actions.split(", "))


@when(parsers.parse('the human merges "{card_id}"'))
def when_human_merges(ctx: OrchCtx, card_id: str) -> None:
    assert ctx.runner is not None
    ctx.runner.merge_card(card_id)


@then(parsers.parse('card "{card_id}" settles as "{status}"'))
def then_settles(ctx: OrchCtx, card_id: str, status: str) -> None:
    wait_until(lambda: ctx.card(card_id).status.value == status)


@then(parsers.parse('card "{card_id}" settles as "{status}" asking an A or B question'))
def then_settles_asking(ctx: OrchCtx, card_id: str, status: str) -> None:
    wait_until(
        lambda: ctx.card(card_id).status.value == status and bool(ctx.card(card_id).feedback_question)
    )


@then(parsers.parse('the escalation question for "{card_id}" includes decisions from both "{c1}" and "{c2}"'))
def then_escalation_decisions(ctx: OrchCtx, card_id: str, c1: str, c2: str) -> None:
    q = ctx.card(card_id).feedback_question or ""
    assert "Approach A" in q
    assert "Approach B" in q


@given(parsers.parse('a running card "{card_id}" and a waiting child "{child_id}" with status "{status}"'))
def given_card_and_child(ctx: OrchCtx, card_id: str, child_id: str, status: str) -> None:
    ctx.store.create_card(card_id=card_id, title=f"Lead {card_id}", status=CardStatus.RUNNING)
    ctx.store.create_card(
        card_id=child_id,
        title=f"Child {child_id}",
        parent_id=card_id,
        status=CardStatus(status),
    )


@when(parsers.parse('MCP is invoked with worker card id "{card_id}"'))
def when_mcp_env(ctx: OrchCtx, card_id: str) -> None:
    ctx.mcp_env[CARD_ID_ENV] = card_id


@then(parsers.parse('calling board_respawn for "{card_id}" is rejected'))
def then_respawn_rejected(ctx: OrchCtx, card_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    resp = _call_mcp(
        ctx.store,
        "board_respawn",
        {"card_id": card_id},
        monkeypatch=monkeypatch,
        card_id_env=ctx.mcp_env[CARD_ID_ENV],
    )
    assert "error" in resp


@then(parsers.parse('calling card_submit_evidence for "{card_id}" is rejected'))
def then_evidence_rejected(ctx: OrchCtx, card_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    resp = _call_mcp(
        ctx.store,
        "card_submit_evidence",
        {"card_id": card_id, "commit_sha": "x", "test_cmd": "pytest", "exit_code": 0, "summary": "nope"},
        monkeypatch=monkeypatch,
        card_id_env=ctx.mcp_env[CARD_ID_ENV],
    )
    assert "error" in resp


@when(parsers.parse('the worker appends a note to "{card_id}" claiming trust "{trust}"'))
def when_append_high_note(ctx: OrchCtx, card_id: str, trust: str, monkeypatch: pytest.MonkeyPatch) -> None:
    resp = _call_mcp(
        ctx.store,
        "card_append_note",
        {"card_id": card_id, "text": "Forged constraint", "trust": trust},
        monkeypatch=monkeypatch,
        card_id_env=ctx.mcp_env[CARD_ID_ENV],
    )
    assert "result" in resp


@then(parsers.parse('the appended note is stored with trust "{trust}"'))
def then_note_trust(ctx: OrchCtx, trust: str) -> None:
    entries = ctx.store.list_timeline(ctx.mcp_env[CARD_ID_ENV])
    forged = [e for e in entries if e.text == "Forged constraint"]
    assert forged and forged[-1].trust.value == trust


@given(parsers.parse('a running Lead Card "{card_id}" with workspace "{workspace}"'))
def given_lead_workspace(ctx: OrchCtx, card_id: str, workspace: str) -> None:
    ctx.store.create_card(
        card_id=card_id,
        title=f"Lead {card_id}",
        status=CardStatus.RUNNING,
        workspace_dir=workspace,
    )


@given(parsers.parse('a running Lead Card "{card_id}"'))
def given_lead(ctx: OrchCtx, card_id: str) -> None:
    ctx.store.create_card(card_id=card_id, title=f"Lead {card_id}", status=CardStatus.RUNNING)


@when(parsers.parse('MCP is invoked from a Take Over session of card "{card_id}"'))
def when_takeover_session(ctx: OrchCtx, card_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx.mcp_env[CARD_ID_ENV] = card_id
    monkeypatch.setenv(TAKEOVER_ENV, "1")


@when(parsers.parse('the human creates a mergeable child "{title}" with auto_start true'))
def when_takeover_child(ctx: OrchCtx, title: str, monkeypatch: pytest.MonkeyPatch) -> None:
    response = _call_mcp(
        ctx.store,
        "board_create_card",
        {"title": title, "isolation": "mergeable", "auto_start": True},
        monkeypatch=monkeypatch,
        card_id_env=ctx.mcp_env[CARD_ID_ENV],
    )
    payload = json.loads(response["result"]["content"][0]["text"])
    ctx.last_created = ctx.card(payload["card"]["id"])


@when(parsers.parse('the worker creates a mergeable child "{title}" claiming origin "{origin}" and auto_start true'))
def when_worker_mergeable_child(
    ctx: OrchCtx, title: str, origin: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    resp = _call_mcp(
        ctx.store,
        "board_create_card",
        {"title": title, "origin": origin, "isolation": "ovnfs_mergeable", "auto_start": True},
        monkeypatch=monkeypatch,
        card_id_env=ctx.mcp_env[CARD_ID_ENV],
    )
    payload = json.loads(resp["result"]["content"][0]["text"])["card"]
    ctx.last_created = ctx.card(payload["id"])


@when(parsers.parse('the worker creates a host_direct child "{title}" with auto_start true'))
def when_worker_host_child(ctx: OrchCtx, title: str, monkeypatch: pytest.MonkeyPatch) -> None:
    resp = _call_mcp(
        ctx.store,
        "board_create_card",
        {"title": title, "isolation": "host_direct", "auto_start": True},
        monkeypatch=monkeypatch,
        card_id_env=ctx.mcp_env[CARD_ID_ENV],
    )
    payload = json.loads(resp["result"]["content"][0]["text"])["card"]
    ctx.last_host_child = ctx.card(payload["id"])


@then(parsers.parse('the created child has parent "{parent_id}"'))
def then_child_parent(ctx: OrchCtx, parent_id: str) -> None:
    assert ctx.last_created is not None
    assert ctx.last_created.parent_id == parent_id


@then(parsers.parse('the created child inherits workspace "{workspace}"'))
def then_child_workspace(ctx: OrchCtx, workspace: str) -> None:
    assert ctx.last_created is not None
    assert ctx.last_created.workspace_dir == workspace


@then(parsers.parse('the created child has origin "{origin}" and trust "{trust}"'))
def then_child_origin_trust(ctx: OrchCtx, origin: str, trust: str) -> None:
    assert ctx.last_created is not None
    assert ctx.last_created.origin == origin
    assert ctx.last_created.trust.value == trust


@then(parsers.parse('the created child has status "{status}"'))
def then_child_status(ctx: OrchCtx, status: str) -> None:
    assert ctx.last_created is not None
    assert ctx.last_created.status.value == status


@then(parsers.parse('the host_direct child has status "{status}"'))
def then_host_child_status(ctx: OrchCtx, status: str) -> None:
    assert ctx.last_host_child is not None
    assert ctx.last_host_child.status.value == status


@then(parsers.parse('creating a child with a different parent_id than "{parent_id}" is rejected'))
def then_other_parent_rejected(ctx: OrchCtx, parent_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx.store.create_card(card_id="HUG-OTHER", title="Other root")
    resp = _call_mcp(
        ctx.store,
        "board_create_card",
        {"title": "Sneaky child", "parent_id": "HUG-OTHER"},
        monkeypatch=monkeypatch,
        card_id_env=parent_id,
    )
    assert "error" in resp


@then("resolving workspace for an agent_derived ephemeral card fails closed")
def then_ephemeral_fails_closed(ctx: OrchCtx) -> None:
    cfg = WorkspacesConfig(
        fallback_order=["missing"],
        providers={"missing": WorkspaceProviderSpec(name="missing", kind="ovnfs", binary="nonexistent-ovnfs-bin-xyz")},
    )
    resolver = WorkspaceManager(config=cfg)
    with pytest.raises(RuntimeError, match="isolated"):
        resolver.ensure_workspace(
            base_dir=ctx.main,
            card_id="HUG-313.1",
            isolation="ovnfs_ephemeral",
            require_isolated=True,
        )


@when(parsers.parse('a Lead Card "{card_id}" is created in lane "{lane}"'))
def when_lead_lane(ctx: OrchCtx, card_id: str, lane: str) -> None:
    ctx.store.create_card(card_id=card_id, title=f"Lead {card_id}", priority=Priority.DEEP)


@when(parsers.parse('ephemeral subtasks "{c1}", "{c2}", and "{c3}" are created under "{parent_id}"'))
def when_ephemeral_subtasks(ctx: OrchCtx, c1: str, c2: str, c3: str, parent_id: str) -> None:
    for cid in (c1, c2, c3):
        ctx.store.create_card(
            card_id=cid,
            title=f"Spike {cid}",
            parent_id=parent_id,
            isolation="ovnfs_ephemeral",
            inject_prompt="prompts/research.md",
            status=CardStatus.NEEDS_REVIEW,
        )


@when(
    parsers.parse(
        'a synthesis subtask "{card_id}" is created under "{parent_id}" with depends_on_ids "{deps}" and auto_start true'
    )
)
def when_synth_fanin(ctx: OrchCtx, card_id: str, parent_id: str, deps: str) -> None:
    dep_list = [d.strip() for d in deps.split(",")]
    status = ctx.store.start_status(depends_on_ids=dep_list)
    ctx.store.create_card(
        card_id=card_id,
        title=f"Synthesis {card_id}",
        parent_id=parent_id,
        depends_on_ids=dep_list,
        status=status,
    )


@when(
    parsers.parse('a subtask "{card_id}" is created with depends_on_ids "{deps}" and auto_start true')
)
@when(
    parsers.parse('a card "{card_id}" is created with depends_on_ids "{deps}" and auto_start true')
)
def when_card_fanin(ctx: OrchCtx, card_id: str, deps: str) -> None:
    dep_list = [d.strip() for d in deps.split(",")]
    status = ctx.store.start_status(depends_on_ids=dep_list)
    ctx.store.create_card(card_id=card_id, title=f"Card {card_id}", depends_on_ids=dep_list, status=status)


@then(parsers.parse('card "{card_id}" has status "{status}" and zero worker runs'))
def then_status_zero_runs(ctx: OrchCtx, card_id: str, status: str) -> None:
    assert ctx.card(card_id).status.value == status
    assert ctx.store.list_worker_runs(card_id) == []


@then(parsers.parse('card "{card_id}" remains "{status}" with zero worker runs'))
def then_remains_zero_runs(ctx: OrchCtx, card_id: str, status: str) -> None:
    assert ctx.card(card_id).status.value == status
    assert ctx.store.list_worker_runs(card_id) == []


@when(parsers.parse('the human accepts "{c1}" and "{c2}" as done'))
def when_accept_two(ctx: OrchCtx, c1: str, c2: str) -> None:
    ctx.store.force_done(c1, note="Accepted")
    ctx.store.force_done(c2, note="Accepted")


@when(parsers.re(r'^the human accepts "(?P<card_id>[^"]+)" as done$'))
def when_accept_one(ctx: OrchCtx, card_id: str) -> None:
    ctx.store.force_done(card_id, note="Accepted")


@then(parsers.parse('card "{card_id}" automatically transitions to status "{status}"'))
def then_auto_status(ctx: OrchCtx, card_id: str, status: str) -> None:
    assert ctx.card(card_id).status.value == status


@when(parsers.parse('the human rejects "{card_id}"'))
def when_reject(ctx: OrchCtx, card_id: str) -> None:
    ctx.store.reject_card(card_id, comment="Not needed")


@when(parsers.parse('"{card_id}" is forced done by the human'))
def when_force_done(ctx: OrchCtx, card_id: str) -> None:
    ctx.store.force_done(card_id, note="Done")


@given(parsers.parse('a legacy SQLite board where "{child_id}" depends_on_id "{dep_id}"'))
def given_legacy_dep(ctx: OrchCtx, child_id: str, dep_id: str) -> None:
    db = ctx.tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE cards (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            priority TEXT NOT NULL,
            lane TEXT NOT NULL,
            status TEXT NOT NULL,
            parent_id TEXT,
            depends_on_id TEXT,
            dimmed INTEGER NOT NULL DEFAULT 0,
            preset TEXT NOT NULL,
            recommended_preset TEXT NOT NULL,
            inject_prompt TEXT NOT NULL,
            recommended_prompt TEXT NOT NULL,
            isolation TEXT NOT NULL,
            recommended_isolation TEXT NOT NULL,
            route_matched TEXT NOT NULL,
            origin TEXT NOT NULL,
            trust TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            status_changed_at REAL NOT NULL,
            approved_sha TEXT,
            session_id TEXT NOT NULL,
            evidence_json TEXT,
            feedback_question TEXT,
            last_exit_code INTEGER,
            last_stderr_tail TEXT NOT NULL DEFAULT '',
            last_diff_stat TEXT NOT NULL DEFAULT ''
        );
        """
    )
    conn.execute(
        "INSERT INTO cards VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            dep_id, "Dep", "P1", "standard", "running", None, None, 0,
            "standard", "standard", "prompts/implement.md", "prompts/implement.md",
            "ovnfs_mergeable", "ovnfs_mergeable", "default", "user_direct", "high",
            1, 1.0, 1.0, 1.0, None, "s1", None, None, None, "", "",
        ),
    )
    conn.execute(
        "INSERT INTO cards VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            child_id, "Child", "P1", "standard", "blocked", None, dep_id, 0,
            "standard", "standard", "prompts/implement.md", "prompts/implement.md",
            "ovnfs_mergeable", "ovnfs_mergeable", "default", "user_direct", "high",
            1, 1.0, 1.0, 1.0, None, "s2", None, None, None, "", "",
        ),
    )
    conn.commit()
    conn.close()


@when("the board store reopens with migrations")
def when_reopen_legacy(ctx: OrchCtx) -> None:
    ctx.store = BoardStore(ctx.tmp_path / "legacy.sqlite", clock=ctx.clock)


@then(parsers.parse('card "{card_id}" reports depends_on_ids containing "{dep_id}"'))
def then_reports_dep(ctx: OrchCtx, card_id: str, dep_id: str) -> None:
    assert dep_id in ctx.card(card_id).depends_on_ids


@when(parsers.parse('a Lead Card "{card_id}" is created with a high-trust human note "{note}"'))
def when_lead_note(ctx: OrchCtx, card_id: str, note: str) -> None:
    ctx.store.create_card(card_id=card_id, title=f"Lead {card_id}", status=CardStatus.RUNNING)
    ctx.store.append_timeline(card_id, kind="human", actor="You", text=note, trust=TrustLevel.HIGH)
    ctx.store.append_timeline(
        card_id, kind="human", actor="You (Approve)", text="Approved & dispatched.", trust=TrustLevel.HIGH
    )


@when(
    parsers.parse(
        'subtasks "{c1}" and "{c2}" are forced done with summaries, decisions, and persisted report paths'
    )
)
def when_subtasks_done_context(ctx: OrchCtx, c1: str, c2: str) -> None:
    for cid, summary, choice in (
        (c1, f"Summary of {c1}", f"Choice in {c1}"),
        (c2, f"Summary of {c2}", f"Choice in {c2}"),
    ):
        report_file = ctx.tmp_path / "logs" / cid / "report.out"
        report_file.parent.mkdir(parents=True, exist_ok=True)
        report_file.write_text("RAW TRANSCRIPT SECRET\n", encoding="utf-8")
        ctx.store.create_card(card_id=cid, title=f"Spike {cid}", parent_id="HUG-340", status=CardStatus.RUNNING)
        ctx.store.mark_needs_review(
            card_id=cid,
            commit_sha=f"sha-{cid}",
            test_cmd="pytest",
            summary=summary,
            output_path=str(report_file),
        )
        ctx.store.submit_evidence(
            card_id=cid,
            commit_sha=f"sha-{cid}",
            test_cmd="pytest",
            exit_code=0,
            summary=summary,
            decisions=[
                DecisionItem(
                    category="assumption",
                    choice=choice,
                    alternatives="Other",
                    reason="Evidence",
                    risk="Low",
                    needs_human_ack=False,
                )
            ],
        )
        ctx.store.force_done(cid, note="Accepted")


@when(parsers.parse('a sibling card "{card_id}" is running under "{parent_id}"'))
def when_sibling_running(ctx: OrchCtx, card_id: str, parent_id: str) -> None:
    ctx.store.create_card(card_id=card_id, title="Sibling work", parent_id=parent_id, status=CardStatus.RUNNING)


@when(parsers.parse('a downstream card "{card_id}" with depends_on_ids "{deps}" starts'))
def when_downstream_starts(ctx: OrchCtx, card_id: str, deps: str) -> None:
    dep_list = [d.strip() for d in deps.split(",")]
    card = ctx.store.create_card(
        card_id=card_id,
        title="Synthesize",
        parent_id="HUG-340",
        depends_on_ids=dep_list,
        status=CardStatus.RUNNING,
    )
    adapter = ConflictWorkerAdapter(ctx.store, script=[], resolved_text="")
    runner = WorkerRunner(store=ctx.store, adapter=adapter, workspace_dir=ctx.main, logs_dir=ctx.tmp_path / "logs")
    ctx.last_prompt = runner._build_prompt(card, handoff=None, provider="ovnfs", cwd=ctx.main)


@then(parsers.parse('the prompt for "{card_id}" includes the parent high-trust note'))
def then_prompt_parent_note(ctx: OrchCtx, card_id: str) -> None:
    assert "Keep SQLite as sole source of truth" in ctx.last_prompt


@then(
    parsers.parse(
        'the prompt for "{card_id}" includes labelled medium-trust summary, decisions, and report path of "{c1}" and "{c2}"'
    )
)
def then_prompt_upstream(ctx: OrchCtx, card_id: str, c1: str, c2: str) -> None:
    assert "medium-trust" in ctx.last_prompt.lower()
    for cid in (c1, c2):
        assert f"Summary of {cid}" in ctx.last_prompt
        assert f"Choice in {cid}" in ctx.last_prompt
        assert f"{cid}/report.out" in ctx.last_prompt


@then(parsers.parse('the prompt for "{card_id}" includes sibling coordinate for "{sib_id}"'))
def then_prompt_sibling(ctx: OrchCtx, card_id: str, sib_id: str) -> None:
    assert sib_id in ctx.last_prompt
    assert "Sibling work" in ctx.last_prompt


@then(parsers.parse('the prompt for "{card_id}" omits raw worker transcripts and boilerplate approval notes'))
def then_prompt_omits(ctx: OrchCtx, card_id: str) -> None:
    assert "RAW TRANSCRIPT SECRET" not in ctx.last_prompt
    assert "Approved & dispatched" not in ctx.last_prompt


@when(parsers.parse("the worker creates {count:d} children"))
def when_worker_fans_out(ctx: OrchCtx, count: int, monkeypatch: pytest.MonkeyPatch) -> None:
    for index in range(count):
        resp = _call_mcp(
            ctx.store,
            "board_create_card",
            {"title": f"child {index}"},
            monkeypatch=monkeypatch,
            card_id_env=ctx.mcp_env[CARD_ID_ENV],
        )
        assert "error" not in resp, resp


@then("creating one more child is rejected naming max_children_per_parent")
def then_fan_out_capped(ctx: OrchCtx, monkeypatch: pytest.MonkeyPatch) -> None:
    resp = _call_mcp(
        ctx.store,
        "board_create_card",
        {"title": "one too many"},
        monkeypatch=monkeypatch,
        card_id_env=ctx.mcp_env[CARD_ID_ENV],
    )
    assert "max_children_per_parent=8" in resp["error"]["message"]


@then(parsers.parse('card "{card_id}" has exactly {count:d} children'))
def then_child_count(ctx: OrchCtx, card_id: str, count: int) -> None:
    assert sum(c.parent_id == card_id for c in ctx.store.list_cards()) == count


@given(parsers.parse("{count:d} running cards and a worker runner whose turns are held open"))
def given_held_runner(ctx: OrchCtx, count: int) -> None:
    for index in range(count):
        ctx.store.create_card(card_id=f"HUG-37{index}", title=f"Queued {index}", status=CardStatus.RUNNING)
    adapter = ConflictWorkerAdapter(ctx.store, script=["hold"] * count, resolved_text="")
    ctx.adapter = adapter
    ctx.runner = WorkerRunner(
        store=ctx.store,
        adapter=adapter,
        workspace_dir=ctx.main,
        logs_dir=ctx.tmp_path / "logs",
        settings=RuntimeSettings(session_backend="subprocess"),
    )
    # The scripted double reports the mock workspace, so no checkout tool is involved.
    adapter.name = "mock"


@when("the scheduler ticks")
def when_scheduler_ticks(ctx: OrchCtx) -> None:
    assert ctx.runner is not None
    assert ctx.runner.dispatch_unclaimed_running_cards() == 4


@then(parsers.parse("exactly {active:d} workers are active and {queued:d} running cards stay queued"))
def then_capped(ctx: OrchCtx, active: int, queued: int) -> None:
    assert ctx.runner is not None and ctx.adapter is not None
    wait_until(lambda: len(ctx.adapter.prompts) == active)  # type: ignore[union-attr]
    assert ctx.runner.dispatch_unclaimed_running_cards() == 0
    runs = ctx.store.list_worker_runs()
    assert len(runs) == active
    waiting = {c.id for c in ctx.store.list_cards() if c.status == CardStatus.RUNNING}
    assert len(waiting - {str(r["card_id"]) for r in runs}) == queued


@when("the held turns finish and the scheduler ticks again")
def when_release_and_tick(ctx: OrchCtx) -> None:
    assert ctx.runner is not None and ctx.adapter is not None
    ctx.adapter.release.set()

    def _drained() -> bool:
        assert ctx.runner is not None
        ctx.runner.dispatch_unclaimed_running_cards()
        return all(c.status != CardStatus.RUNNING for c in ctx.store.list_cards())

    wait_until(_drained)


@then("every card has had exactly one worker turn")
def then_one_turn_each(ctx: OrchCtx) -> None:
    ran = sorted(str(r["card_id"]) for r in ctx.store.list_worker_runs())
    assert ran == sorted(c.id for c in ctx.store.list_cards())

