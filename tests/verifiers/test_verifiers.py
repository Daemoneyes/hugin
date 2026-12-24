"""Deterministic verifier and CAS invariant tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from hugin.models import CardStatus, TrustLevel
from hugin.store import BoardStore, CasConflictError, SimulatedClock


def test_cas_prevents_silent_overwrite_on_concurrent_update(tmp_path: Path) -> None:
    store = BoardStore(tmp_path / "hugin.sqlite", clock=SimulatedClock())
    card = store.create_card(card_id="HUG-10", title="CAS test", status=CardStatus.RUNNING)
    assert card.version == 1

    updated = store.update_status("HUG-10", CardStatus.BLOCKED, expected_version=1)
    assert updated.version == 2

    with pytest.raises(CasConflictError):
        store.update_status("HUG-10", CardStatus.RUNNING, expected_version=1)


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
