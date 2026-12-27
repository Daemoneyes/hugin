"""E2E: the OMP adapter's Tern invocation and the dashboard Takeover action, against a fake `tern` CLI."""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path
from typing import Any

from hugin.adapters import OmpAdapter
from hugin.config import RuntimeSettings, load_presets
from hugin.models import CardStatus
from hugin.runner import WorkerRunner
from hugin.server import HuginHTTPServer
from hugin.sessions import TernSessionBackend, _inspect, _reset_tern_inspect_cache
from hugin.store import BoardStore, SimulatedClock


def test_child_card_with_live_parent_uses_tern_tab(tmp_path: Path, doubles: Any) -> None:
    settings = RuntimeSettings(session_poll_seconds=0.02, graceful_stop_seconds=2.0)
    backend = TernSessionBackend(OmpAdapter(live=True, settings=settings), settings)
    backend._new_session("HUG-1", cwd=str(tmp_path), argv=["echo", "parent"])

    backend._new_session("HUG-2", cwd=str(tmp_path), argv=["echo", "child"], parent_id="HUG-1")

    tab_calls = [call for call in doubles.tern.calls() if call[:2] == ["new", "tab"]]
    assert tab_calls == [["new", "tab", "hugin-hug-1", "--cwd", str(tmp_path), "--keep-open", "--json", "--", "echo", "child"]]


def test_child_card_without_live_parent_falls_back_to_session(tmp_path: Path, doubles: Any) -> None:
    settings = RuntimeSettings(session_poll_seconds=0.02, graceful_stop_seconds=2.0)
    backend = TernSessionBackend(OmpAdapter(live=True, settings=settings), settings)

    backend._new_session("HUG-2", cwd=str(tmp_path), argv=["echo", "child"], parent_id="HUG-1")

    session_calls = [call for call in doubles.tern.calls() if call[:2] == ["new", "session"]]
    assert session_calls == [["new", "session", "hugin-hug-2", "--cwd", str(tmp_path), "--keep-open", "--json", "--", "echo", "child"]]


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
        doubles.wait_until(lambda: doubles.tern.session("hugin-hug-500") is not None)
        session = doubles.tern.session("hugin-hug-500")

        argv = session["argv"]
        spec = load_presets()["cheap"]
        assert argv[:2] == ["env", "HUGIN_CARD_ID=HUG-500"]
        assert Path(argv[2]).name == "omp"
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

        doubles.tern.finish_turn("hugin-hug-500", text="HUGIN_OK")
        runner.wait_for("HUG-500", timeout=10.0)
        done = store.get_card("HUG-500")
        assert done is not None and done.status == CardStatus.NEEDS_REVIEW
        assert Path(done.last_output_path).read_text(encoding="utf-8") == "HUGIN_OK"

        runner.complete_card("HUG-500")
        assert doubles.tern.session("hugin-hug-500") is None
    finally:
        runner.stop_worker("HUG-500")
        server.shutdown()
        server.server_close()
