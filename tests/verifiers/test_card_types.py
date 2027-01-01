"""Card type specs: tool allow-lists, creation defaults, review eligibility, and queued-card recovery."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from hugin.adapters import OmpAdapter
from hugin.card_types import load_card_types
from hugin.config import ReviewSettings, load_settings
from hugin.decision import LifecycleDecider
from hugin.mcp_server import serve_mcp_stdio
from hugin.models import Card, CardStatus
from hugin.store import BoardStore, SimulatedClock


@pytest.fixture
def store(tmp_path: Path) -> BoardStore:
    return BoardStore(tmp_path / "hugin.sqlite", clock=SimulatedClock())


def _mcp_create(store: BoardStore, **arguments: Any) -> dict[str, Any]:
    params = {"name": "board_create_card", "arguments": arguments}
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    out = io.StringIO()
    serve_mcp_stdio(store, stdin=io.StringIO(json.dumps(request) + "\n"), stdout=out)
    card: dict[str, Any] = json.loads(json.loads(out.getvalue())["result"]["content"][0]["text"])["card"]
    return card


@pytest.mark.parametrize(
    ("playbook", "kind", "preset", "isolation", "held", "tools"),
    [
        ("prompts/research.md", "SPIKE", "deep", "ephemeral", True, None),
        ("prompts/orchestrate.md", "ORCH", "deep", "ephemeral", True, None),
        ("prompts/implement.md", "FEAT", "standard", "mergeable", False, None),
        ("prompts/draft.md", "CHORE", "cheap", "mergeable", False, None),
        ("prompts/rca.md", "RCA", "standard", "ephemeral", True, None),
        ("prompts/review.md", "REVIEW", "standard", "ephemeral", True, "read,grep,glob"),
        ("prompts/verifier.md", "VERIFIER", "standard", "ephemeral", True, "read,grep,glob,bash"),
    ],
)
def test_playbook_drives_defaults_tools_and_hold(
    store: BoardStore, tmp_path: Path, playbook: str, kind: str, preset: str, isolation: str, held: bool, tools: str | None
) -> None:
    created = _mcp_create(store, title="Card", inject_prompt=playbook)
    assert (created["kind"], created["preset"], created["isolation"]) == (kind, preset, isolation)

    card = store.create_card(title="Run", status=CardStatus.RUNNING, inject_prompt=playbook)
    assert (card.preset, card.isolation) == (preset, isolation)
    adapter = OmpAdapter(settings=load_settings())
    build_cmd = adapter.build_command(card, cwd=str(tmp_path), prompt="go")
    session_cmd = adapter.session_command(card, prompt="go", resume=False, report_path=tmp_path / "turn.json")
    assert "--no-tools" not in session_cmd, "omp rejects --no-tools combined with --extension"
    if tools is None:
        assert "--no-tools" not in build_cmd
        assert "--no-lsp" not in session_cmd
    else:
        assert "--no-tools" in build_cmd and f"--tools={tools}" in build_cmd
        assert "--no-lsp" in session_cmd and f"--tools={tools}" in session_cmd

    done = store.submit_evidence(card_id=card.id, commit_sha="abc", test_cmd="t", exit_code=0, summary="ok")
    assert done.status == (CardStatus.NEEDS_REVIEW if held else CardStatus.DONE)


def test_restricted_card_type_stays_restricted_outside_ephemeral(store: BoardStore, tmp_path: Path) -> None:
    card = store.create_card(title="Gates", inject_prompt="prompts/verifier.md", isolation="mergeable")
    cmd = OmpAdapter().build_command(card, cwd=str(tmp_path), prompt="go")
    assert "--tools=read,grep,glob,bash" in cmd


def test_restricted_card_never_uses_tern_backend(store: BoardStore, tmp_path: Path) -> None:
    from hugin.sessions import SubprocessBackend, TernSessionBackend

    card = store.create_card(title="Review", inject_prompt="prompts/review.md")
    settings = load_settings()
    adapter = OmpAdapter(live=True, settings=settings)
    assert SubprocessBackend(adapter, settings).can_start(card)
    assert not TernSessionBackend(adapter, settings).can_start(card)


@pytest.mark.parametrize(
    ("playbook", "action"), [("prompts/draft.md", "self_review"), ("prompts/implement.md", "spawn_review")]
)
def test_auto_review_follows_card_type_eligibility(store: BoardStore, playbook: str, action: str) -> None:
    decider = LifecycleDecider(review_settings=ReviewSettings(mode="auto"))
    card: Card = store.create_card(title="Big change", inject_prompt=playbook, preset="deep")
    assert decider.should_spawn_review(card, diff_lines=999, diff_files=9).action == action


def test_restricted_policy_with_empty_allow_list_is_rejected(tmp_path: Path) -> None:
    source = Path(__file__).parents[2] / "config" / "defaults" / "card_types.toml"
    broken = source.read_text(encoding="utf-8").replace('readonly = ["read", "grep", "glob"]', "readonly = []")
    (tmp_path / "card_types.toml").write_text(broken, encoding="utf-8")
    with pytest.raises(ValueError, match="readonly"):
        load_card_types(tmp_path)


def test_restart_blocks_interrupted_cards_but_keeps_queued_ones_running(store: BoardStore) -> None:
    active = store.create_card(title="Active", status=CardStatus.RUNNING)
    queued = store.create_card(title="Queued", status=CardStatus.RUNNING)
    store.start_worker_run(card_id=active.id, preset="standard", inject_prompt="", isolation="mergeable")

    store.reconcile_orphaned_runs()

    statuses = {c.id: c.status for c in store.list_cards()}
    assert statuses == {active.id: CardStatus.BLOCKED, queued.id: CardStatus.RUNNING}
