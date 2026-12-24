"""BDD step definitions for card kind, idle auto-archive and the history API."""

from __future__ import annotations

import json
import threading
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from hugin.models import CardStatus
from hugin.server import HuginHTTPServer
from hugin.store import SECONDS_PER_HOUR, BoardStore, SimulatedClock

scenarios("../features/archive.feature")

CARD_ID = "HUG-1"


@dataclass
class ArchiveCtx:
    clock: SimulatedClock
    store: BoardStore
    server: HuginHTTPServer
    cards: list[dict[str, Any]] = field(default_factory=list)

    def get(self, path: str) -> dict[str, Any]:
        url = f"http://127.0.0.1:{self.server.server_address[1]}{path}"
        with urllib.request.urlopen(url) as resp:
            out: dict[str, Any] = json.loads(resp.read())
            return out

    def state_card(self) -> dict[str, Any]:
        return next(c for c in self.cards if c["id"] == CARD_ID)


@pytest.fixture
def archive(tmp_path: Path) -> Iterator[ArchiveCtx]:
    clock = SimulatedClock()
    store = BoardStore(tmp_path / "archive.sqlite", clock=clock)
    server = HuginHTTPServer(("127.0.0.1", 0), store=store, config_dir=tmp_path)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield ArchiveCtx(clock=clock, store=store, server=server)
    server.shutdown()
    server.server_close()


@given(parsers.parse('a card titled "{title}" with playbook "{playbook}"'))
def titled_card(archive: ArchiveCtx, title: str, playbook: str) -> None:
    archive.store.create_card(card_id=CARD_ID, title=title, inject_prompt=playbook)


@given("a board with finished and unfinished cards")
def mixed_board(archive: ArchiveCtx) -> None:
    store = archive.store
    store.create_card(
        card_id="API-1",
        title="Throttle clients",
        description="Add a Rate Limit",
        project_id="api",
        project_prefix="API",
        status=CardStatus.DONE,
    )
    archive.clock.advance(SECONDS_PER_HOUR)
    store.create_card(card_id="HUG-1", title="Add export", status=CardStatus.ARCHIVED)
    archive.clock.advance(SECONDS_PER_HOUR)
    store.create_card(card_id="HUG-2", title="fix clipped pane", status=CardStatus.DONE)
    store.create_card(card_id="HUG-3", title="fix export, still open", status=CardStatus.RUNNING)


@given("the card is marked done")
@when("the card is marked done")
def mark_done(archive: ArchiveCtx) -> None:
    archive.store.update_status(CARD_ID, CardStatus.DONE)


@when(parsers.parse("{hours:d} hours pass"))
def hours_pass(archive: ArchiveCtx, hours: int) -> None:
    archive.clock.advance(hours * SECONDS_PER_HOUR)


@when("a note is added to the card")
def add_note(archive: ArchiveCtx) -> None:
    archive.store.append_timeline(CARD_ID, kind="human", actor="You", text="still looking")


@when("an overlap event is recorded on the card")
def record_overlap(archive: ArchiveCtx) -> None:
    store = archive.store
    store.create_card(card_id="HUG-2", title="Other", status=CardStatus.RUNNING)
    store.declare_active_paths("HUG-2", ["a.py"])
    # Overlap entries are written without bumping the card's updated_at.
    assert store.declare_active_paths(CARD_ID, ["a.py"])


@when("maintenance runs")
def maintenance(archive: ArchiveCtx) -> None:
    archive.store.run_maintenance()


@when("the dashboard requests its state")
def request_state(archive: ArchiveCtx) -> None:
    archive.cards = archive.get("/api/state")["cards"]


@when(parsers.re(r'the history is requested with "(?P<query>.*)"'))
def request_history(archive: ArchiveCtx, query: str) -> None:
    archive.cards = archive.get(f"/api/archive?{query}")["cards"]


@then(parsers.parse('the card has kind "{kind}"'))
def card_kind(archive: ArchiveCtx, kind: str) -> None:
    assert archive.state_card()["kind"] == kind


@then("the status changed 1 hour before the last update")
def status_changed(archive: ArchiveCtx) -> None:
    card = archive.state_card()
    assert card["updated_at"] - card["status_changed_at"] == SECONDS_PER_HOUR


@then(parsers.parse('the card has status "{status}"'))
def card_status(archive: ArchiveCtx, status: str) -> None:
    card = archive.store.get_card(CARD_ID)
    assert card is not None
    assert card.status.value == status


@then(parsers.re(r'the history lists "(?P<ids>.*)"'))
def history_lists(archive: ArchiveCtx, ids: str) -> None:
    assert ", ".join(c["id"] for c in archive.cards) == ids
