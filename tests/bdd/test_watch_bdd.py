"""BDD tests for deterministic card state transition watching."""

from __future__ import annotations

from typing import Any

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from hugin.cli import detect_card_transitions

scenarios("../features/watch.feature")


class WatchContext:
    def __init__(self) -> None:
        self.previous: dict[str, dict[str, Any]] = {}
        self.current: dict[str, dict[str, Any]] = {}
        self.card_filter: set[str] = set()
        self.target_states: set[str] = {"needs_review", "blocked", "failed", "done", "resolving_conflict"}
        self.transitions: list[dict[str, Any]] = []


@pytest.fixture
def ctx() -> WatchContext:
    return WatchContext()


@given(parsers.parse('a watcher snapshot with card "{card_id}" in "{status}"'))
def given_watcher_snapshot(ctx: WatchContext, card_id: str, status: str) -> None:
    ctx.previous = {card_id: {"id": card_id, "title": f"Card {card_id}", "status": status, "kind": "FEAT"}}
    ctx.current = dict(ctx.previous)


@given(parsers.parse('card "{card_id}" is in "{status}"'))
def given_second_card(ctx: WatchContext, card_id: str, status: str) -> None:
    ctx.previous[card_id] = {"id": card_id, "title": f"Card {card_id}", "status": status, "kind": "FEAT"}
    ctx.current = dict(ctx.previous)


@when(parsers.parse('the board remains in "{status}" for card "{card_id}"'))
def when_board_remains(ctx: WatchContext, card_id: str, status: str) -> None:
    ctx.current[card_id] = {**ctx.current[card_id], "status": status}


@when(parsers.parse('both cards enter "{status}"'))
def when_both_enter(ctx: WatchContext, status: str) -> None:
    ctx.current = {
        card_id: {**card, "status": status}
        for card_id, card in ctx.current.items()
    }


@when(parsers.parse('the watcher filters card "{card_id}" to state "{status}"'))
def when_filter(ctx: WatchContext, card_id: str, status: str) -> None:
    ctx.card_filter = {card_id}
    ctx.target_states = {status}


@then("no matching transition is emitted")
def then_no_transition(ctx: WatchContext) -> None:
    ctx.transitions = detect_card_transitions(ctx.previous, ctx.current, ctx.target_states, ctx.card_filter)
    assert ctx.transitions == []


@then(parsers.parse('only card "{card_id}" is emitted'))
def then_only_card(ctx: WatchContext, card_id: str) -> None:
    ctx.transitions = detect_card_transitions(ctx.previous, ctx.current, ctx.target_states, ctx.card_filter)
    assert [event["card_id"] for event in ctx.transitions] == [card_id]
