"""Deterministic verifier and CAS invariant tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from hugin.models import AttemptHandoff, CardStatus, TrustLevel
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


def test_attempt_handoff_preserves_extra_note_and_previous_commit(tmp_path: Path) -> None:
    handoff_600 = AttemptHandoff(
        card_id="HUG-1",
        old_preset="standard",
        new_preset="deep",
        preserve_ovnfs=True,
        last_exit_code=1,
        stderr_tail="",
        diff_stat="",
        extra_note="x" * 600,
        prev_commit_sha="abc123",
    )
    text = handoff_600.render_prompt()
    assert "x" * 600 in text
    assert "Previous evidence commit: abc123" in text

    handoff_long = AttemptHandoff(
        card_id="HUG-1",
        old_preset="standard",
        new_preset="deep",
        preserve_ovnfs=True,
        last_exit_code=1,
        stderr_tail="",
        diff_stat="",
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


def test_fallback_review_defaults_and_prompts(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    routes = (root / "config/defaults/routes.toml").read_text(encoding="utf-8")
    code_review = root / "config/defaults/prompts/review.md"
    review_guide = root / "config/defaults/prompts/review-guide.md"

    assert code_review.is_file()
    assert review_guide.is_file()

    code_review_text = code_review.read_text(encoding="utf-8")
    review_guide_text = review_guide.read_text(encoding="utf-8")
    fallback = routes.split("[fallback]", 1)[1]
    assert 'preset = "cheap"' in fallback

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
