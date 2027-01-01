"""E2E: the OMP adapter's Tern invocation and the dashboard Takeover action, against a fake `tern` CLI."""

from __future__ import annotations

import json
import threading
import urllib.request
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from hugin.adapters import OmpAdapter, WorkerRunResult
from hugin.config import RuntimeSettings, load_presets
from hugin.models import Card, CardStatus
from hugin.runner import WorkerRunner
from hugin.server import HuginHTTPServer
from hugin.sessions import (
    SessionBackend,
    TernSessionBackend,
    _inspect,
    _reset_tern_inspect_cache,
    _session_matches_card,
    _session_name,
)
from hugin.store import BoardStore, SimulatedClock


def _card(tmp_path: Path, card_id: str, title: str, **fields: Any) -> Card:
    store = BoardStore(tmp_path / f"{card_id}.sqlite", clock=SimulatedClock())
    card = store.create_card(card_id=card_id, title=title, status=CardStatus.RUNNING)
    return replace(card, **fields)


@pytest.mark.parametrize(
    ("card_id", "title", "fields", "expected"),
    [
        (
            "BILL-3",
            "Research: H2 2026 frontier automated code review",
            {"project_id": "billing-svc"},
            "billing-svc/res-h2-2026-code-review--BILL-3",
        ),
        (
            "BILL-19",
            "Review PR #4397: Helm CI test framework",
            {"project_id": "billing-svc"},
            "billing-svc/rev-pr4397-helm-ci--BILL-19",
        ),
        (
            "HUG-12",
            "Fix RBAC cache TTL",
            {"workspace_dir": "/src/acme/billing"},
            "acme-billing/fix-rbac-cache-ttl--HUG-12",
        ),
        (
            "HUG-13",
            "Fix RBAC cache TTL",
            {"workspace_dir": "/src/globex-labs/billing"},
            "globex-labs-billing/fix-rbac-cache-ttl--HUG-13",
        ),
        ("HUG-14", "fix(cache): stale TTL", {"workspace_dir": "/home/me/workspace/billing"}, "hug/fix-stale-ttl--HUG-14"),
        (
            "RES-9",
            "Research: FishWoWaterA RSI & Memory series vs Munin",
            {"project_id": "research"},
                "research/fishwowatera-rsi-memory-series--RES-9",
        ),
        ("HUG-15", "DIRECT: rotate tokens", {}, "hug/dir-rotate-tokens--HUG-15"),
        ("HUG-16", "Queue depth", {"inject_prompt": "prompts/research.md"}, "hug/res-queue-depth--HUG-16"),
        ("HUG-17", "Queue depth", {"inject_prompt": "prompts/review.md"}, "hug/rev-queue-depth--HUG-17"),
        ("HUG-18", "Queue depth", {"inject_prompt": "prompts/orchestrate.md"}, "hug/orch-queue-depth--HUG-18"),
        ("HUG-19", "Fixture cleanup", {"inject_prompt": "prompts/implement.md"}, "hug/fixture-cleanup--HUG-19"),
        ("HUG-20", "!!!", {}, "hug/HUG-20"),
    ],
)
def test_session_name(tmp_path: Path, card_id: str, title: str, fields: dict[str, str], expected: str) -> None:
    name = _session_name(_card(tmp_path, card_id, title, **fields))
    assert name == expected
    assert _session_matches_card(name, card_id)


def test_session_match_covers_legacy_names_without_prefix_collisions() -> None:
    assert _session_matches_card("hugin-authz-3", "AUTHZ-3")
    assert _session_matches_card("billing/fix-cache--AUTHZ-3", "AUTHZ-3")
    assert not _session_matches_card("billing/fix-cache--AUTHZ-30", "AUTHZ-3")
    assert not _session_matches_card("hugin-authz-30", "AUTHZ-3")
    assert not _session_matches_card("billing/AUTHZ-30", "AUTHZ-3")
    assert not _session_matches_card("", "AUTHZ-3")


def test_child_card_with_live_parent_uses_tern_tab(tmp_path: Path, doubles: Any) -> None:
    settings = RuntimeSettings(session_poll_seconds=0.02, graceful_stop_seconds=2.0)
    backend = TernSessionBackend(OmpAdapter(live=True, settings=settings), settings)
    backend._new_session(_card(tmp_path, "HUG-1", "Parent work"), cwd=str(tmp_path), argv=["echo", "parent"])

    child = _card(tmp_path, "HUG-2", "Child work")
    backend._new_session(child, cwd=str(tmp_path), argv=["echo", "child"], parent_id="HUG-1")

    tab_calls = [call for call in doubles.tern.calls() if call[:2] == ["new", "tab"]]
    assert tab_calls == [
        ["new", "tab", "hug/parent-work--HUG-1", "--cwd", str(tmp_path), "--keep-open", "--json", "--", "echo", "child"]
    ]
    backend.stop("HUG-2")
    assert doubles.tern.session("hug/parent-work--HUG-1") is not None, "closing a child tab keeps the parent"


def test_child_card_without_live_parent_falls_back_to_session(tmp_path: Path, doubles: Any) -> None:
    settings = RuntimeSettings(session_poll_seconds=0.02, graceful_stop_seconds=2.0)
    backend = TernSessionBackend(OmpAdapter(live=True, settings=settings), settings)

    child = _card(tmp_path, "HUG-2", "Child work")
    backend._new_session(child, cwd=str(tmp_path), argv=["echo", "child"], parent_id="HUG-1")

    session_calls = [call for call in doubles.tern.calls() if call[:2] == ["new", "session"]]
    assert session_calls == [
        ["new", "session", "hug/child-work--HUG-2", "--cwd", str(tmp_path), "--keep-open", "--json", "--", "echo", "child"]
    ]


class RecordingSessionBackend(SessionBackend):
    name = "recording"

    def __init__(self) -> None:
        self.stopped: list[str] = []

    def can_start(self, card: Card) -> bool:
        return True

    def start(
        self,
        card: Card,
        *,
        cwd: str,
        prompt: str,
        resume: bool,
        report_path: Path,
        cancel: threading.Event,
        on_pid: Callable[[int], None],
    ) -> WorkerRunResult:
        raise AssertionError("recording backend does not start worker turns")

    def stop(self, card_id: str) -> bool:
        self.stopped.append(card_id)
        return True


def test_tern_inspection_is_shared_and_cached_for_ten_seconds(doubles: Any) -> None:
    _reset_tern_inspect_cache()
    assert _inspect() is not None
    assert _inspect() is not None
    inspect_calls = [call for call in doubles.tern.calls() if call[:1] == ["inspect"]]
    assert len(inspect_calls) == 1


def test_e2e_live_omp_card_runs_in_tern_and_dashboard_takeover_focuses_it(tmp_path: Path, doubles: Any) -> None:
    store = BoardStore(tmp_path / "board.sqlite", clock=SimulatedClock())
    card = store.create_card(card_id="HUG-500", title="Ship it", status=CardStatus.RUNNING, preset="cheap")
    settings = RuntimeSettings(session_poll_seconds=0.02, graceful_stop_seconds=2.0)
    runner = WorkerRunner(
        store=store,
        adapter=OmpAdapter(live=True, settings=settings),
        workspace_dir=tmp_path,
        logs_dir=tmp_path / "logs",
        settings=settings,
    )
    runner.workspaces.config.fallback_order = ["direct"]
    server = HuginHTTPServer(("127.0.0.1", 0), store=store, runner=runner)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        runner.dispatch("HUG-500")
        doubles.wait_until(lambda: doubles.tern.session("hug/ship--HUG-500") is not None)
        session = doubles.tern.session("hug/ship--HUG-500")

        argv = session["argv"]
        spec = load_presets()["cheap"]
        assert argv[:3] == ["env", "HUGIN_CARD_ID=HUG-500", "HUGIN_TAKEOVER="]
        assert Path(argv[3]).name == "omp"
        assert "-p" not in argv, "a sidebar session must stay interactive"
        assert f"--session-id={card.session_id}" in argv
        assert f"--model={spec.default_model}" in argv
        assert f"--smol={spec.smol_model}" in argv
        extension = next(a for a in argv if a.startswith("--extension=")).removeprefix("--extension=")
        assert Path(extension).is_file()
        assert "Ship it" in argv[-1]

        req = urllib.request.Request(
            f"http://127.0.0.1:{server.server_address[1]}/api/action",
            data=json.dumps({"kind": "takeover", "card_id": "HUG-500"}).encode("utf-8"),
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            takeover = json.loads(resp.read())["takeover"]
        assert takeover["mode"] == "tern_focused"
        assert f"--model={spec.default_model}" in takeover["command"]
        assert ["focus", str(session["id"])] in doubles.tern.calls()

        doubles.tern.finish_turn("hug/ship--HUG-500", text="HUGIN_OK")
        runner.wait_for("HUG-500", timeout=10.0)
        done = store.get_card("HUG-500")
        assert done is not None and done.status == CardStatus.NEEDS_REVIEW
        assert Path(done.last_output_path).read_text(encoding="utf-8") == "HUGIN_OK"

        runner.complete_card("HUG-500")
        assert doubles.tern.session("hug/ship--HUG-500") is None
    finally:
        runner.stop_worker("HUG-500")
        server.shutdown()
        server.server_close()


def test_merge_done_card_closes_session(tmp_path: Path) -> None:
    store = BoardStore(tmp_path / "board.sqlite", clock=SimulatedClock())
    store.create_card(card_id="HUG-501", title="Already done", status=CardStatus.DONE)
    store.set_active_workspace("HUG-501", checkout_path="/gone/ovnfs/checkout", provider="ovnfs")
    backend = RecordingSessionBackend()
    runner = WorkerRunner(
        store=store,
        adapter=OmpAdapter(live=False),
        workspace_dir=tmp_path,
        logs_dir=tmp_path / "logs",
        backends=[backend],
    )

    runner.merge_card("HUG-501")

    assert backend.stopped == ["HUG-501"]


@pytest.mark.parametrize("initial_status", [CardStatus.NEEDS_REVIEW, CardStatus.DONE])
def test_force_done_closes_session(tmp_path: Path, initial_status: CardStatus) -> None:
    store = BoardStore(tmp_path / "board.sqlite", clock=SimulatedClock())
    store.create_card(card_id="HUG-502", title="Finish it", status=initial_status)
    backend = RecordingSessionBackend()
    runner = WorkerRunner(
        store=store,
        adapter=OmpAdapter(live=False),
        workspace_dir=tmp_path,
        logs_dir=tmp_path / "logs",
        backends=[backend],
    )

    runner.complete_card("HUG-502")

    assert backend.stopped == ["HUG-502"]
