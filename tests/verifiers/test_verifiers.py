"""Deterministic verifier and CAS invariant tests."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from hugin.adapters import OmpAdapter
from hugin.config import DecisionSettings, load_settings
from hugin.decision import HttpDecisionClient
from hugin.models import CardStatus, HandoffBrief, TrustLevel
from hugin.server import DASHBOARD_HTML
from hugin.store import BoardStore, CasConflictError, SimulatedClock


def test_cas_prevents_silent_overwrite_on_concurrent_update(tmp_path: Path) -> None:
    store = BoardStore(tmp_path / "hugin.sqlite", clock=SimulatedClock())
    card = store.create_card(card_id="HUG-10", title="CAS test", status=CardStatus.RUNNING)
    assert card.version == 1

    updated = store.update_status("HUG-10", CardStatus.BLOCKED, expected_version=1)
    assert updated.version == 2

    with pytest.raises(CasConflictError):
        store.update_status("HUG-10", CardStatus.RUNNING, expected_version=1)


def test_handoff_brief_preserves_extra_note_and_previous_commit() -> None:
    handoff_600 = HandoffBrief(
        card_id="HUG-1",
        old_preset="standard",
        new_preset="deep",
        preserve_workspace=True,
        last_exit_code=1,
        extra_note="x" * 600,
        prev_commit_sha="abc123",
    )
    text = handoff_600.render_prompt()
    assert "x" * 600 in text
    assert "Previous evidence commit: abc123" in text

    handoff_long = HandoffBrief(
        card_id="HUG-1",
        old_preset="standard",
        new_preset="deep",
        preserve_workspace=True,
        last_exit_code=1,
        extra_note="y" * 2001,
    )
    assert "[truncated]" in handoff_long.render_prompt()


def test_unchanged_commit_sha_records_warning(tmp_path: Path) -> None:
    store = BoardStore(tmp_path / "hugin.sqlite", clock=SimulatedClock())
    store.create_card(card_id="HUG-UNCHANGED", title="Same SHA", status=CardStatus.RUNNING)
    store.submit_evidence(
        card_id="HUG-UNCHANGED",
        commit_sha="abc123",
        test_cmd="pytest -q",
        exit_code=0,
        summary="passed",
    )
    store.submit_evidence(
        card_id="HUG-UNCHANGED",
        commit_sha="abc123",
        test_cmd="pytest -q",
        exit_code=0,
        summary="passed again",
    )

    entries = store.list_timeline("HUG-UNCHANGED")
    assert any("Unchanged commit_sha re-submitted (abc123)" in entry.text for entry in entries)


def test_evidence_gate_rejects_nonzero_exit_and_accepts_zero(tmp_path: Path) -> None:
    store = BoardStore(tmp_path / "hugin.sqlite", clock=SimulatedClock())
    store.create_card(card_id="HUG-11", title="Evidence test", status=CardStatus.RUNNING)

    res_fail = store.submit_evidence(
        card_id="HUG-11",
        commit_sha="1111111",
        test_cmd="pytest -q",
        exit_code=1,
        summary="failed",
        diff_stat="1 file",
    )
    assert res_fail.status == CardStatus.RUNNING

    res_ok = store.submit_evidence(
        card_id="HUG-11",
        commit_sha="2222222",
        test_cmd="pytest -q",
        exit_code=0,
        summary="passed",
        diff_stat="1 file",
    )
    assert res_ok.status == CardStatus.DONE


def test_done_card_rejects_merge_and_clears_stale_checkout(tmp_path: Path) -> None:
    store = BoardStore(tmp_path / "hugin.sqlite", clock=SimulatedClock())
    store.create_card(card_id="HUG-13", title="Done stale checkout", status=CardStatus.DONE)
    store.set_active_workspace("HUG-13", checkout_path="/gone/ovnfs/HUG-13", provider="ovnfs")

    with pytest.raises(ValueError, match="already done"):
        store.begin_merge("HUG-13")

    card = store.get_card("HUG-13")
    assert card is not None
    assert card.status == CardStatus.DONE


def test_done_card_merge_buttons_are_not_rendered() -> None:
    assert "const canMerge=c=>c.mergeable&&c.status==='needs_review';" in DASHBOARD_HTML
    assert "c.status==='needs_review'||c.status==='done'" not in DASHBOARD_HTML


def test_deep_review_is_limited_to_needs_review() -> None:
    assert "c.status==='needs_review'?`<button" in DASHBOARD_HTML
    assert "Deep Review" in DASHBOARD_HTML
    server_source = (Path(__file__).resolve().parents[2] / "src/hugin/server.py").read_text(encoding="utf-8")
    assert 'elif kind == "deep_review":' in server_source


def test_review_defaults_and_prompts() -> None:
    root = Path(__file__).resolve().parents[2]
    settings = load_settings(root / "config/defaults")
    assert settings.review.primary_model == "github-copilot/gpt-6.2-sol-1m"
    assert settings.review.max_debate_rounds == 3

    code_review = root / "config/defaults/prompts/review.md"
    review_guide = root / "config/defaults/prompts/review-guide.md"
    assert code_review.is_file()
    assert review_guide.is_file()

    code_review_text = code_review.read_text(encoding="utf-8")
    review_guide_text = review_guide.read_text(encoding="utf-8")
    for heading in (
        "## Exact diff boundary", "## Three-Pass Review", "## Actionable Finding Admission",
        "## High-Risk Evidence Certificate", "## Actionable findings", "## Needs runtime verification",
        "## Review coverage",
    ):
        assert heading in code_review_text

    for heading in (
        "## Quick Context", "## Review Boundary", "## Partition Tags", "## Visual Review Map",
        "## Behavioral Contract", "## Symbol-Level Focus", "## Risk-Ranked Reviewer Questions",
        "## Verification / Evidence Map", "## Evidence Limits", "## Mechanical Appendix",
    ):
        assert heading in review_guide_text
    assert "Mermaid first" in review_guide_text
    assert "Mermaid first" not in code_review_text


def test_export_markdown_and_jsonl(tmp_path: Path) -> None:
    store = BoardStore(tmp_path / "hugin.sqlite", clock=SimulatedClock())
    store.create_card(card_id="HUG-12", title="Export check", status=CardStatus.RUNNING)
    store.append_timeline("HUG-12", kind="human", actor="You", text="Keep it boring", trust=TrustLevel.HIGH)

    out_dir = tmp_path / "export"
    written = store.export_plain_text(out_dir)
    assert (out_dir / "cards" / "HUG-12.md").exists()
    assert (out_dir / "events.jsonl").exists()
    assert len(written) >= 2
    assert "Keep it boring" in (out_dir / "cards" / "HUG-12.md").read_text(encoding="utf-8")


def test_omp_adapter_model_override_and_readonly_review(tmp_path: Path) -> None:
    store = BoardStore(tmp_path / "hugin.sqlite", clock=SimulatedClock())
    card = store.create_card(
        card_id="HUG-REV-1",
        title="Deep review",
        status=CardStatus.RUNNING,
        preset="cheap",
        model_override="github-copilot/gpt-6.2-sol-1m",
        inject_prompt="prompts/review.md",
        isolation="ephemeral",
    )
    cmd = OmpAdapter().build_command(card, cwd=str(tmp_path), prompt="review diff")
    assert "--model=github-copilot/gpt-6.2-sol-1m" in cmd
    assert "--no-tools" in cmd
    assert "--tools=read,grep,glob" in cmd
    assert not any(arg.startswith("--smol=") for arg in cmd)


def test_http_decision_client_single_token_and_openai_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import json

    class _FakeResp(io.BytesIO):
        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    sent_payloads: list[dict[str, object]] = []

    def _fake_urlopen(req: object, timeout: float = 5.0) -> _FakeResp:
        data = getattr(req, "data", b"{}")
        payload = json.loads(data.decode("utf-8"))
        sent_payloads.append(payload)
        if payload.get("max_tokens") == 1:
            body = {"choices": [{"message": {"content": "B"}}]}
        else:
            body = {"choices": [{"message": {"content": json.dumps({"choice": "spawn_review", "confidence": 0.9, "reason": "risky"})}}]}
        return _FakeResp(json.dumps(body).encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)

    c_tok = HttpDecisionClient(
        DecisionSettings(enabled=True, base_url="http://127.0.0.1:9999", model="decision-31b", api_style="single_token")
    )
    r_tok = c_tok.decide(prompt="Pick one", choices=("self_review", "spawn_review"))
    assert r_tok.choice == "spawn_review"
    assert r_tok.confidence == 1.0
    assert sent_payloads[0]["max_tokens"] == 1

    c_json = HttpDecisionClient(
        DecisionSettings(enabled=True, base_url="http://127.0.0.1:9999", model="decision-json", api_style="openai")
    )
    r_json = c_json.decide(prompt="Pick one", choices=("self_review", "spawn_review"))
    assert r_json.choice == "spawn_review"
    assert r_json.confidence == 0.9

    # Malformed multi-char single-token response like "Abstain" must be rejected, not mapped to "A".
    def _abstain_urlopen(req: object, timeout: float = 5.0) -> _FakeResp:
        body = {"choices": [{"message": {"content": "Abstain"}}]}
        return _FakeResp(json.dumps(body).encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", _abstain_urlopen)
    with pytest.raises(ValueError, match="invalid single-token"):
        c_tok.decide(prompt="Pick one", choices=("self_review", "spawn_review"))


def test_legacy_db_migration_allows_creating_new_cards(tmp_path: Path) -> None:
    import sqlite3

    db = tmp_path / "legacy.sqlite"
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
            session_id TEXT NOT NULL
        );
        INSERT INTO cards VALUES (
            'HUG-1', 'Old card', 'P1', 'standard', 'failed', NULL, NULL, 0,
            'standard', 'standard', 'prompts/implement.md', 'prompts/implement.md',
            'ovnfs_mergeable', 'ovnfs_mergeable', 'default', 'user_direct', 'high',
            1, 1.0, 1.0, 1.0, 'sess-1'
        );
        """
    )
    conn.commit()
    conn.close()

    store = BoardStore(db, clock=SimulatedClock())
    old = store.get_card("HUG-1")
    assert old is not None
    assert old.status == CardStatus.BLOCKED
    assert old.isolation == "mergeable"

    # Creating a brand-new card must succeed without NOT NULL errors on dropped legacy columns.
    created = store.create_card(title="New card after upgrade")
    assert created.id == "HUG-2"
    store.close()


def test_legacy_tier2_mode_migrates_in_load_settings(tmp_path: Path) -> None:
    (tmp_path / "hugin.toml").write_text('[review]\ntier2_mode = "auto"\n', encoding="utf-8")
    settings = load_settings(tmp_path)
    assert settings.review.mode == "auto"


def test_custom_review_playbook_keeps_readonly_tools(tmp_path: Path) -> None:
    (tmp_path / "hugin.toml").write_text('[review]\nplaybook = "prompts/custom-review.md"\n', encoding="utf-8")
    store = BoardStore(tmp_path / "hugin.sqlite", clock=SimulatedClock())
    card = store.create_card(
        card_id="HUG-REV-2",
        title="Custom review",
        status=CardStatus.RUNNING,
        model_override="github-copilot/gpt-6.2-sol-1m",
        inject_prompt="prompts/custom-review.md",
        isolation="ephemeral",
    )
    cmd = OmpAdapter(config_dir=tmp_path).build_command(card, cwd=str(tmp_path), prompt="review")
    assert "--no-tools" in cmd
    assert "--tools=read,grep,glob" in cmd


def test_done_via_mcp_evidence_closes_session_backend(tmp_path: Path) -> None:
    import threading
    from collections.abc import Callable

    from hugin.adapters import MockAdapter, WorkerRunResult
    from hugin.models import Card
    from hugin.runner import WorkerRunner
    from hugin.sessions import SessionBackend

    stopped: list[str] = []

    class _TrackingBackend(SessionBackend):
        name = "tracking"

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
            store.submit_evidence(
                card_id=card.id, commit_sha="abc1234", test_cmd="pytest", exit_code=0, summary="done"
            )
            return MockAdapter().run_card(card, cwd=cwd, prompt=prompt)

        def stop(self, card_id: str) -> bool:
            stopped.append(card_id)
            return True

    store = BoardStore(tmp_path / "hugin.sqlite", clock=SimulatedClock())
    store.create_card(card_id="HUG-DONE-1", title="Auto done", status=CardStatus.RUNNING, isolation="direct")
    runner = WorkerRunner(
        store=store,
        adapter=MockAdapter(),
        workspace_dir=tmp_path,
        logs_dir=tmp_path / "logs",
        backends=[_TrackingBackend()],
    )
    runner.dispatch("HUG-DONE-1")
    runner.wait_for("HUG-DONE-1", timeout=5.0)
    card = store.get_card("HUG-DONE-1")
    assert card is not None and card.status == CardStatus.DONE
    assert stopped == ["HUG-DONE-1"]


def test_review_of_migration_is_additive(tmp_path: Path) -> None:
    db = tmp_path / "board.sqlite"
    store = BoardStore(db)
    store.create_card(card_id="HUG-1", title="Keep me", description="payload")
    store.append_timeline("HUG-1", kind="human", actor="You", text="note")
    store.close()
    conn = sqlite3.connect(db)
    conn.execute("ALTER TABLE cards DROP COLUMN review_of")
    conn.commit()
    conn.close()

    reopened = BoardStore(db)
    card = reopened.get_card("HUG-1")
    assert card is not None
    assert (card.title, card.description, card.review_of) == ("Keep me", "payload", None)
    assert "note" in [e.text for e in reopened.list_timeline("HUG-1")]
    reopened.close()
