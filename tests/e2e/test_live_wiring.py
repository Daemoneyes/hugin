"""Full-flow E2E wiring tests: Needs Review + Done, Block/Unblock, Pluggable Workspaces, Origin check, live ovnfs & live omp."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from conftest import ConflictWorkerAdapter, wait_until

from hugin.adapters import (
    MockAdapter,
    OmpAdapter,
    ProviderErrorInfo,
    WorkerRunResult,
    classify_provider_error,
)
from hugin.config import (
    RuntimeSettings,
    WorkspaceProviderSpec,
    WorkspacesConfig,
    init_user_config,
    load_presets,
    load_settings,
)
from hugin.models import CardStatus, Priority, TrustLevel
from hugin.router import DecisionRouter, ProbeAnswer, StaticDecisionClient
from hugin.runner import WorkerRunner
from hugin.server import HuginHTTPServer
from hugin.store import BoardStore, SimulatedClock
from hugin.workspaces import OvnfsManager, WorkspaceManager


def _post(url: str, body: dict[str, Any], *, origin: str | None = None) -> dict[str, Any]:
    headers = {"Content-Type": "application/json"}
    if origin is not None:
        headers["Origin"] = origin
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        out: dict[str, Any] = json.loads(resp.read().decode("utf-8"))
        return out


def _get(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=10) as resp:
        out: dict[str, Any] = json.loads(resp.read().decode("utf-8"))
        return out


def test_e2e_approve_enters_needs_review_then_human_done_unlocks_dependent(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    init_user_config(cfg_dir)
    presets = load_presets(cfg_dir)
    assert set(presets.keys()) == {"cheap", "standard", "deep"}
    settings = load_settings(cfg_dir)
    assert settings.done_archive_after_hours == 72.0

    store = BoardStore(tmp_path / "board.sqlite", clock=SimulatedClock())
    store.create_card(card_id="HUG-300", title="Parent feature", priority=Priority.DEEP, lane="deep")
    store.create_card(
        card_id="HUG-300.1",
        title="Step 1 implementation",
        description="Fix race in cache refresh",
        priority=Priority.DEEP,
        lane="deep",
        parent_id="HUG-300",
        status=CardStatus.AWAITING_APPROVAL,
        preset="cheap",
        inject_prompt="prompts/draft.md",
    )
    store.create_card(
        card_id="HUG-300.2",
        title="Step 2 verification",
        priority=Priority.DEEP,
        lane="deep",
        parent_id="HUG-300",
        depends_on_id="HUG-300.1",
        status=CardStatus.BLOCKED,
        preset="deep",
        inject_prompt="prompts/review.md",
    )

    runner = WorkerRunner(
        store=store,
        adapter=MockAdapter(exit_code=0, commit_sha="abc9876", summary="step 1 green"),
        workspace_dir=tmp_path,
        config_dir=cfg_dir,
        logs_dir=tmp_path / "logs",
    )
    server = HuginHTTPServer(("127.0.0.1", 0), store=store, runner=runner, config_dir=cfg_dir)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        # Cross-origin POST must be rejected
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            _post(f"http://127.0.0.1:{port}/api/cards", {"title": "evil"}, origin="https://evil.example")
        assert exc_info.value.code == 403

        # Approve dispatches worker -> enters needs_review (NOT fake done!)
        res = _post(
            f"http://127.0.0.1:{port}/api/approve",
            {
                "card_id": "HUG-300.1",
                "preset": "standard",
                "inject_prompt": "prompts/implement.md",
                "isolation": "ovnfs_mergeable",
                "comment": "Upgrade to standard preset",
            },
        )
        assert res["ok"] is True
        runner.wait_for("HUG-300.1", timeout=10.0)

        c1 = store.get_card("HUG-300.1")
        c2 = store.get_card("HUG-300.2")
        assert c1 is not None and c1.status == CardStatus.NEEDS_REVIEW
        assert c1.preset == "standard"
        assert c2 is not None and c2.status == CardStatus.BLOCKED

        # Full output report is persisted and readable via /api/output/<card_id>
        out = _get(f"http://127.0.0.1:{port}/api/output/HUG-300.1")
        assert out["ok"] is True
        assert "step 1 green" in out["content"]

        # Human 1-click Done transitions to DONE and unlocks dependent subtask
        _post(f"http://127.0.0.1:{port}/api/action", {"kind": "force_done", "card_id": "HUG-300.1"})
        c1_done = store.get_card("HUG-300.1")
        c2_unlocked = store.get_card("HUG-300.2")
        assert c1_done is not None and c1_done.status == CardStatus.DONE
        assert c2_unlocked is not None and c2_unlocked.status == CardStatus.RUNNING
    finally:
        server.shutdown()
        server.server_close()


def test_e2e_worker_failure_marks_failed_then_respawn_and_block_unblock(tmp_path: Path) -> None:
    store = BoardStore(tmp_path / "respawn.sqlite", clock=SimulatedClock())
    store.create_card(
        card_id="HUG-401",
        title="Flaky race fix",
        status=CardStatus.RUNNING,
        preset="cheap",
        inject_prompt="prompts/draft.md",
    )
    failing_runner = WorkerRunner(
        store=store,
        adapter=MockAdapter(exit_code=1, commit_sha="bad01", summary="FAIL TestRace"),
        workspace_dir=tmp_path,
        logs_dir=tmp_path / "logs",
    )
    failing_runner.dispatch("HUG-401")
    failing_runner.wait_for("HUG-401", timeout=10.0)
    c_fail = store.get_card("HUG-401")
    assert c_fail is not None and c_fail.status == CardStatus.FAILED
    assert c_fail.last_exit_code == 1

    # Respawn upgrading cheap -> standard
    succeeding_runner = WorkerRunner(
        store=store,
        adapter=MockAdapter(exit_code=0, commit_sha="good02", summary="PASS TestRace"),
        workspace_dir=tmp_path,
        logs_dir=tmp_path / "logs",
    )
    handoff = succeeding_runner.respawn(
        "HUG-401", new_preset="standard", reset_ovnfs=False, note="Use sync.Mutex"
    )
    succeeding_runner.wait_for("HUG-401", timeout=10.0)
    assert handoff.preserve_ovnfs is True
    assert handoff.new_preset == "standard"
    c_rev = store.get_card("HUG-401")
    assert c_rev is not None and c_rev.status == CardStatus.NEEDS_REVIEW

    # Human moves card to Blocked with reason, then Unblock & Resume
    succeeding_runner.block_card("HUG-401", reason="Waiting for upstream schema merge")
    c_blk = store.get_card("HUG-401")
    assert c_blk is not None and c_blk.status == CardStatus.BLOCKED
    assert "schema merge" in c_blk.blocked_reason

    succeeding_runner.unblock_card("HUG-401", note="Schema merged, please finish verification")
    succeeding_runner.wait_for("HUG-401", timeout=10.0)
    c_resumed = store.get_card("HUG-401")
    assert c_resumed is not None and c_resumed.status == CardStatus.NEEDS_REVIEW
    assert c_resumed.blocked_reason == ""


def test_provider_error_classification() -> None:
    assert classify_provider_error("429 Too Many Requests").kind == "transient"
    assert classify_provider_error("502 Bad Gateway").kind == "transient"
    assert classify_provider_error("stream closed before finish_reason").kind == "transient"
    assert classify_provider_error("401 unauthorized: login required").kind == "permanent"
    assert classify_provider_error("unknown model gpt-unknown").kind == "permanent"
    assert classify_provider_error("quota exhausted").kind == "permanent"


def test_provider_error_transient_retries_without_human_respawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("hugin.runner.TRANSIENT_BACKOFF_SECONDS", (0.0, 0.0, 0.0))

    class SequencedAdapter(MockAdapter):
        def __init__(self) -> None:
            super().__init__(exit_code=1, summary="mock failure")
            self.calls = 0

        def run_card(self, card: Any, *, cwd: str, prompt: str, resume: bool = False, on_spawn: Any = None) -> WorkerRunResult:
            self.calls += 1
            if self.calls == 1:
                return WorkerRunResult(
                    exit_code=1,
                    commit_sha="bad01",
                    test_cmd="mock-test",
                    summary="503 Service Unavailable",
                    stderr_tail="503 Service Unavailable",
                    provider_error=ProviderErrorInfo(kind="transient", code="unavailable", retryable=True),
                )
            return WorkerRunResult(
                exit_code=0,
                commit_sha="good02",
                test_cmd="mock-test",
                summary="PASS recovered",
            )

    store = BoardStore(tmp_path / "retry.sqlite", clock=SimulatedClock())
    store.create_card(card_id="HUG-501", title="Transient retry", status=CardStatus.RUNNING)
    adapter = SequencedAdapter()
    runner = WorkerRunner(store=store, adapter=adapter, workspace_dir=tmp_path, logs_dir=tmp_path / "logs")

    runner.dispatch("HUG-501")
    runner.wait_for("HUG-501", timeout=10.0)

    card = store.get_card("HUG-501")
    assert adapter.calls == 2
    assert card is not None and card.status == CardStatus.NEEDS_REVIEW


def test_provider_error_max_retries_marks_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("hugin.runner.TRANSIENT_BACKOFF_SECONDS", (0.0, 0.0, 0.0))

    class AlwaysTransientAdapter(MockAdapter):
        def __init__(self) -> None:
            super().__init__(exit_code=1, summary="mock failure")
            self.calls = 0

        def run_card(self, card: Any, *, cwd: str, prompt: str, resume: bool = False, on_spawn: Any = None) -> WorkerRunResult:
            self.calls += 1
            return WorkerRunResult(
                exit_code=1,
                commit_sha="bad01",
                test_cmd="mock-test",
                summary="stream closed before finish_reason",
                stderr_tail="stream closed before finish_reason",
                provider_error=ProviderErrorInfo(kind="transient", code="stream_closed", retryable=True),
            )

    store = BoardStore(tmp_path / "retry-exhaust.sqlite", clock=SimulatedClock())
    store.create_card(card_id="HUG-502", title="Retry exhaustion", status=CardStatus.RUNNING)
    adapter = AlwaysTransientAdapter()
    runner = WorkerRunner(store=store, adapter=adapter, workspace_dir=tmp_path, logs_dir=tmp_path / "logs")

    runner.dispatch("HUG-502")
    runner.wait_for("HUG-502", timeout=10.0)

    card = store.get_card("HUG-502")
    assert adapter.calls == 4
    assert card is not None and card.status == CardStatus.FAILED


def test_provider_error_permanent_fails_immediately(tmp_path: Path) -> None:
    class PermanentAdapter(MockAdapter):
        def __init__(self) -> None:
            super().__init__(exit_code=1, summary="mock failure")
            self.calls = 0

        def run_card(self, card: Any, *, cwd: str, prompt: str, resume: bool = False, on_spawn: Any = None) -> WorkerRunResult:
            self.calls += 1
            return WorkerRunResult(
                exit_code=1,
                commit_sha="bad01",
                test_cmd="mock-test",
                summary="401 unauthorized: login required",
                stderr_tail="401 unauthorized: login required",
                provider_error=ProviderErrorInfo(kind="permanent", code="auth", retryable=False),
            )

    store = BoardStore(tmp_path / "permanent.sqlite", clock=SimulatedClock())
    store.create_card(card_id="HUG-503", title="Permanent provider error", status=CardStatus.RUNNING)
    adapter = PermanentAdapter()
    runner = WorkerRunner(store=store, adapter=adapter, workspace_dir=tmp_path, logs_dir=tmp_path / "logs")

    runner.dispatch("HUG-503")
    runner.wait_for("HUG-503", timeout=10.0)

    card = store.get_card("HUG-503")
    assert adapter.calls == 1
    assert card is not None and card.status == CardStatus.FAILED


def test_router_strict_fail_closed_and_workspace_fallback(tmp_path: Path) -> None:
    router = DecisionRouter()
    # LOW trust + ephemeral MUST still require human approval
    dec_low = router.route(
        title="External ticket RCA request",
        origin="external_untrusted",
        trust=TrustLevel.LOW,
        client=StaticDecisionClient(
            {
                "complexity": ProbeAnswer("simple", 0.99),
                "playbook": ProbeAnswer("rca", 0.99),
                "mutability": ProbeAnswer("ephemeral", 0.99),
            }
        ),
    )
    assert dec_low.approval == "human"

    # Disallowed combo implement + ephemeral fails closed
    dec_combo = router.route(
        title="Implement feature",
        origin="user_direct",
        trust=TrustLevel.HIGH,
        client=StaticDecisionClient(
            {
                "complexity": ProbeAnswer("standard", 0.99),
                "playbook": ProbeAnswer("implement", 0.99),
                "mutability": ProbeAnswer("ephemeral", 0.99),
            }
        ),
    )
    assert dec_combo.approval == "human"

    # Pluggable WorkspaceManager falls back transparently to direct when CoW binary is missing
    ws_cfg = WorkspacesConfig(
        fallback_order=["missing_cow", "direct"],
        providers={
            "missing_cow": WorkspaceProviderSpec(name="missing_cow", kind="ovnfs", binary="definitely-not-installed"),
            "direct": WorkspaceProviderSpec(name="direct", kind="direct"),
        },
    )
    wm = WorkspaceManager(config=ws_cfg)
    resolved = wm.ensure_workspace(base_dir=tmp_path, card_id="HUG-FB-1", isolation="ovnfs_ephemeral")
    assert resolved.provider == "direct"
    assert resolved.path == tmp_path
    assert "missing_cow unavailable" in resolved.fallback_note


@pytest.mark.skipif(shutil.which("ovnfs") is None, reason="ovnfs not installed")
def test_live_ovnfs_preserve_default_and_explicit_reset(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@hugin.local"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Hugin"], check=True)
    (repo / "hello.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "hello.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

    mgr = OvnfsManager()
    cid = f"e2e-{tmp_path.name[-6:]}"
    try:
        co1 = mgr.ensure_checkout(repo, cid, reset=False)
        (co1 / "hello.txt").write_text("v2-in-checkout\n", encoding="utf-8")
        co2 = mgr.ensure_checkout(repo, cid, reset=False)
        assert co2 == co1
        assert (co2 / "hello.txt").read_text(encoding="utf-8") == "v2-in-checkout\n"
        co3 = mgr.ensure_checkout(repo, cid, reset=True)
        assert (co3 / "hello.txt").read_text(encoding="utf-8") == "v1\n"
        assert (repo / "hello.txt").read_text(encoding="utf-8") == "v1\n"
    finally:
        mgr.remove_checkout(cid, repo)


@pytest.mark.skipif(shutil.which("omp") is None, reason="omp not installed")
def test_live_omp_ephemeral_stays_until_human_done_then_cleans_up(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@hugin.local"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Hugin"], check=True)
    (repo / "README.md").write_text("# temp repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

    store = BoardStore(tmp_path / "live_omp.sqlite", clock=SimulatedClock())
    store.create_card(
        card_id="HUG-LIVE-1",
        title="Reply with the exact string HUGIN_OK",
        status=CardStatus.RUNNING,
        preset="cheap",
        inject_prompt="prompts/rca.md",
        isolation="ovnfs_ephemeral",
    )
    adapter = OmpAdapter(
        live=True,
        extra_args=["--no-extensions", "--no-skills", "--no-tools"],
    )
    mgr = OvnfsManager()
    runner = WorkerRunner(
        store=store,
        adapter=adapter,
        settings=RuntimeSettings(session_backend="subprocess"),
        workspace_dir=repo,
        ovnfs=mgr,
        logs_dir=tmp_path / "logs",
    )
    try:
        runner.dispatch("HUG-LIVE-1")
        runner.wait_for("HUG-LIVE-1", timeout=60.0)
        card = store.get_card("HUG-LIVE-1")
        assert card is not None
        assert card.status == CardStatus.NEEDS_REVIEW
        assert card.last_output_path and Path(card.last_output_path).exists()
        assert "HUGIN_OK" in Path(card.last_output_path).read_text(encoding="utf-8")
        # Ephemeral checkout stays alive while human reads the report in needs_review
        if mgr.is_available():
            assert mgr.find_checkout_path("HUG-LIVE-1", repo) is not None

        # Once human clicks Done, card transitions to DONE and ephemeral checkout is cleaned up
        runner.complete_card("HUG-LIVE-1", note="Report read and accepted")
        done_card = store.get_card("HUG-LIVE-1")
        assert done_card is not None and done_card.status == CardStatus.DONE
        if mgr.is_available():
            assert mgr.find_checkout_path("HUG-LIVE-1", repo) is None
    finally:
        if mgr.is_available():
            mgr.remove_checkout("HUG-LIVE-1", repo)


@pytest.mark.skipif(shutil.which("ovnfs") is None, reason="ovnfs not installed")
def test_live_ovnfs_merge_done_resolves_conflict_and_drops_checkout(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "hello.txt").write_text("base\n", encoding="utf-8")

    store = BoardStore(tmp_path / "board.sqlite", clock=SimulatedClock())
    store.create_card(card_id="HUG-500", title="Change the greeting", status=CardStatus.RUNNING)
    mgr = OvnfsManager()
    adapter = ConflictWorkerAdapter(store, script=["resolve"], resolved_text="theirs and mine\n")
    runner = WorkerRunner(store=store, adapter=adapter, workspace_dir=repo, logs_dir=tmp_path / "logs")
    server = HuginHTTPServer(("127.0.0.1", 0), store=store, runner=runner)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        checkout = mgr.ensure_checkout(repo, "HUG-500")
        (checkout / "hello.txt").write_text("mine\n", encoding="utf-8")
        store.set_active_workspace("HUG-500", checkout_path=str(checkout), provider="ovnfs")
        store.mark_needs_review(card_id="HUG-500", commit_sha="non-git", test_cmd="gates", summary="greeted")
        (repo / "hello.txt").write_text("theirs\n", encoding="utf-8")

        assert [c["mergeable"] for c in _get(f"{base_url}/api/state")["cards"]] == [True]
        assert _post(f"{base_url}/api/action", {"kind": "merge_done", "card_id": "HUG-500"})["ok"] is True

        def done() -> bool:
            card = store.get_card("HUG-500")
            return card is not None and card.status == CardStatus.DONE

        wait_until(done)
        wait_until(lambda: not checkout.exists())
        assert adapter.cwds == [str(checkout)]
        assert (repo / "hello.txt").read_text(encoding="utf-8") == "theirs and mine\n"
    finally:
        server.shutdown()
        server.server_close()
        mgr.remove_checkout("HUG-500", repo)
