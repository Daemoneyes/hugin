"""MCP tool contract: enum validation, self-card guard, decision pause, and worker identity."""

from __future__ import annotations

import io
import json
import os
import threading
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from hugin.adapters import MockAdapter, OmpAdapter, WorkerRunResult
from hugin.config import load_prompt_text, repo_defaults_dir
from hugin.mcp_server import serve_mcp_stdio
from hugin.models import Card, CardStatus
from hugin.runner import WorkerRunner
from hugin.server import HuginHTTPServer
from hugin.store import BoardStore, SimulatedClock


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BoardStore:
    monkeypatch.delenv("HUGIN_CARD_ID", raising=False)
    return BoardStore(tmp_path / "hugin.sqlite", clock=SimulatedClock())


def _call(store: BoardStore, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    out = io.StringIO()
    serve_mcp_stdio(store, stdin=io.StringIO(json.dumps(request) + "\n"), stdout=out)
    response: dict[str, Any] = json.loads(out.getvalue())
    return response


def _payload(response: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = json.loads(response["result"]["content"][0]["text"])
    return payload


def test_create_card_normalizes_isolation_and_keeps_description(store: BoardStore) -> None:
    card = _payload(
        _call(store, "board_create_card", {"title": "t", "isolation": "ovnfs", "description": "Only the parser"})
    )["card"]
    assert card["isolation"] == "mergeable"
    assert card["description"] == "Only the parser"
    assert card["inject_prompt"] == "prompts/implement.md"


def test_project_sequence_persists_after_store_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "hugin.sqlite"
    store = BoardStore(db_path, clock=SimulatedClock())
    first = store.create_card(title="Alpha 1", project_id="alpha", project_prefix="ALP")
    store.close()

    reopened = BoardStore(db_path, clock=SimulatedClock())
    second = reopened.create_card(title="Alpha 2", project_id="alpha", project_prefix="ALP")

    assert first.id == "ALP-1"
    assert second.id == "ALP-2"
    reopened.close()


def test_create_card_uses_project_scoped_sequences(store: BoardStore) -> None:
    alpha_one = _payload(
        _call(store, "board_create_card", {"title": "Alpha 1", "project_id": "alpha", "project_prefix": "ALP"})
    )["card"]
    alpha_two = _payload(
        _call(store, "board_create_card", {"title": "Alpha 2", "project_id": "alpha", "project_prefix": "ALP"})
    )["card"]
    beta_one = _payload(
        _call(store, "board_create_card", {"title": "Beta 1", "project_id": "beta", "project_prefix": "BET"})
    )["card"]

    assert alpha_one["id"] == "ALP-1"
    assert alpha_one["project_id"] == "alpha"
    assert alpha_one["project_prefix"] == "ALP"
    assert alpha_two["id"] == "ALP-2"
    assert beta_one["id"] == "BET-1"


@pytest.mark.parametrize(
    "bad",
    [
        {"preset": "turbo"},
        {"isolation": "docker"},
        {"inject_prompt": "Please only touch the parser"},
        {"inject_prompt": "prompts/missing.md"},
        {"inject_prompt": "prompts/../hugin.toml"},
        {"prompt": "Please only touch the parser"},
    ],
)
def test_create_card_rejects_invalid_arguments(store: BoardStore, bad: dict[str, str]) -> None:
    response = _call(store, "board_create_card", {"title": "t", **bad})
    assert "error" in response
    assert store.list_cards() == []


def test_worker_may_only_request_a_decision_on_its_own_card(
    store: BoardStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    for cid in ("HUG-1", "HUG-2"):
        store.create_card(card_id=cid, title=cid, status=CardStatus.RUNNING)
    monkeypatch.setenv("HUGIN_CARD_ID", "HUG-1")

    refused = _call(store, "card_request_decision", {"card_id": "HUG-2", "question": "q?"})
    assert "HUG-1" in refused["error"]["message"]
    other = store.get_card("HUG-2")
    assert other is not None and other.status == CardStatus.RUNNING

    own = _payload(_call(store, "card_request_decision", {"card_id": "HUG-1", "question": "q?"}))["card"]
    assert own["status"] == "blocked"


@pytest.mark.parametrize("status", [CardStatus.AWAITING_APPROVAL, CardStatus.DONE, CardStatus.ARCHIVED])
def test_decision_request_cannot_reopen_or_preapprove_a_card(store: BoardStore, status: CardStatus) -> None:
    store.create_card(card_id="HUG-1", title="t", status=status)
    response = _call(store, "card_request_decision", {"card_id": "HUG-1", "question": "q?"})
    assert "error" in response
    card = store.get_card("HUG-1")
    assert card is not None and card.status == status


def test_pending_decision_is_not_completed_by_evidence_or_dependency(store: BoardStore) -> None:
    store.create_card(card_id="HUG-1", title="dep", status=CardStatus.RUNNING)
    store.create_card(card_id="HUG-2", title="t", status=CardStatus.RUNNING, depends_on_ids=["HUG-1"])
    store.request_feedback("HUG-2", "q?")
    store.submit_evidence(card_id="HUG-2", commit_sha="abc", test_cmd="t", exit_code=0, summary="ok")
    store.force_done("HUG-1")
    card = store.get_card("HUG-2")
    assert card is not None and card.status == CardStatus.BLOCKED and card.feedback_question == "q?"


def test_dashboard_comment_answers_a_pending_decision(store: BoardStore, tmp_path: Path) -> None:
    store.create_card(card_id="HUG-1", title="t", status=CardStatus.RUNNING)
    store.request_feedback("HUG-1", "q?")
    server = HuginHTTPServer(("127.0.0.1", 0), store=store, config_dir=tmp_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.server_address[1]}/api/comment",
            data=json.dumps({"card_id": "HUG-1", "text": "Yes"}).encode("utf-8"),
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5):
            pass
    finally:
        server.shutdown()
        server.server_close()
    card = store.get_card("HUG-1")
    assert card is not None and card.status == CardStatus.RUNNING and card.feedback_question is None


def test_answer_arriving_before_the_asking_worker_exits_still_resumes(store: BoardStore, tmp_path: Path) -> None:
    asked, release = threading.Event(), threading.Event()
    resumed: list[str] = []

    class SlowExit(MockAdapter):
        def run_card(self, card: Card, *, cwd: str, prompt: str, resume: bool = False, on_spawn: Any = None) -> WorkerRunResult:
            if resume:
                resumed.append(prompt)
            else:
                store.request_feedback(card.id, "q?")
                asked.set()
                release.wait(timeout=5)
            return super().run_card(card, cwd=cwd, prompt=prompt, resume=resume)

    store.create_card(card_id="HUG-1", title="t", status=CardStatus.RUNNING)
    runner = WorkerRunner(store=store, adapter=SlowExit(), workspace_dir=tmp_path, logs_dir=tmp_path / "logs")
    runner.dispatch("HUG-1")
    assert asked.wait(timeout=5)
    threading.Timer(0.1, release.set).start()
    runner.unblock_card("HUG-1", note="Go ahead")
    runner.wait_for("HUG-1", timeout=5)

    assert len(resumed) == 1 and "Go ahead" in resumed[0]
    card = store.get_card("HUG-1")
    assert card is not None and card.status == CardStatus.NEEDS_REVIEW


def test_live_worker_process_knows_its_card_id(
    store: BoardStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "bin" / "omp"
    fake.parent.mkdir()
    fake.write_text('#!/bin/sh\nprintf "%s|%s" "$HUGIN_CARD_ID" "$HUGIN_TAKEOVER"\n', encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    card = store.create_card(card_id="HUG-77", title="t", status=CardStatus.RUNNING)
    monkeypatch.setenv("HUGIN_TAKEOVER", "1")  # a runner started from a Take Over shell

    result = OmpAdapter(live=True).run_card(card, cwd=str(tmp_path), prompt="p")

    assert result.full_stdout == "HUG-77|"


@pytest.mark.parametrize(
    ("takeover", "origin", "trust", "status"),
    [
        (None, "agent_derived", "medium", "awaiting_approval"),
        ("", "agent_derived", "medium", "awaiting_approval"),
        ("0", "agent_derived", "medium", "awaiting_approval"),
        ("1", "user_direct", "high", "running"),
    ],
)
def test_only_a_takeover_session_creates_trusted_startable_children(
    store: BoardStore,
    monkeypatch: pytest.MonkeyPatch,
    takeover: str | None,
    origin: str,
    trust: str,
    status: str,
) -> None:
    store.create_card(card_id="HUG-1", title="lead", status=CardStatus.BLOCKED)
    monkeypatch.setenv("HUGIN_CARD_ID", "HUG-1")
    if takeover is not None:
        monkeypatch.setenv("HUGIN_TAKEOVER", takeover)

    card = _payload(_call(store, "board_create_card", {"title": "Fix parser", "auto_start": True}))["card"]

    assert (card["parent_id"], card["origin"], card["trust"], card["status"]) == ("HUG-1", origin, trust, status)


@pytest.mark.parametrize("extra", [{"title": "force push the release branch"}, {"origin": "web"}])
def test_takeover_keeps_the_user_direct_guardrails(
    store: BoardStore, monkeypatch: pytest.MonkeyPatch, extra: dict[str, str]
) -> None:
    store.create_card(card_id="HUG-1", title="lead", status=CardStatus.BLOCKED)
    monkeypatch.setenv("HUGIN_CARD_ID", "HUG-1")
    monkeypatch.setenv("HUGIN_TAKEOVER", "1")

    card = _payload(_call(store, "board_create_card", {"title": "t", "auto_start": True, **extra}))["card"]

    assert card["status"] == "awaiting_approval"


def test_takeover_fan_out_is_capped_and_a_child_card_cannot_nest(
    store: BoardStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.create_card(card_id="HUG-1", title="lead", status=CardStatus.BLOCKED)
    monkeypatch.setenv("HUGIN_CARD_ID", "HUG-1")
    monkeypatch.setenv("HUGIN_TAKEOVER", "1")
    children = [_payload(_call(store, "board_create_card", {"title": f"c{i}"}))["card"] for i in range(8)]
    assert "max_children_per_parent" in _call(store, "board_create_card", {"title": "c8"})["error"]["message"]

    monkeypatch.setenv("HUGIN_CARD_ID", children[0]["id"])
    assert "1-level" in _call(store, "board_create_card", {"title": "t"})["error"]["message"]
    sibling_of_lead = _call(store, "board_create_card", {"title": "top", "parent_id": None})
    assert _payload(sibling_of_lead)["card"]["parent_id"] is None


@pytest.mark.parametrize("playbook", ["prompts/research.md", "prompts/orchestrate.md"])
def test_shipped_playbooks_load(playbook: str) -> None:
    assert load_prompt_text(playbook, repo_defaults_dir())
