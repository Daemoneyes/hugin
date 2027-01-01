"""E2E: drive the dashboard in headless Chrome: layout, per-card-type detail templates and task graph."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.request import urlopen

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

import hugin.server
from hugin.config import ReviewSettings, RuntimeSettings, repo_defaults_dir
from hugin.models import Card, CardStatus
from hugin.report import render_markdown
from hugin.server import DASHBOARD_HTML, STATIC_DIR, HuginHTTPServer
from hugin.store import BoardStore

scenarios("../features/dashboard_layout.feature")

BROWSER_TIMEOUT_SECONDS = 20
# Virtual time granted to the page to fetch the stubbed state and render before the DOM is dumped.
SETTLE_VIRTUAL_MILLISECONDS = 1000
# Upper bound for a scripted walk through the served board; the virtual clock skips idle time.
SCRIPT_VIRTUAL_MILLISECONDS = 30_000
# WCAG AA contrast ratio for normal-size text.
READABLE_CONTRAST = 4.5
# Subpixel rounding tolerance for bounding box comparisons.
EDGE_TOLERANCE_PIXELS = 0.5
MACOS_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

LONG_TOKEN = "src/" + "very_long_module_name_" * 12 + "handler.py"
LONG_COMMAND = f"uv run ruff check src tests && uv run mypy src tests && uv run pytest {LONG_TOKEN} -q"
LONG_URL = "https://example.com/" + "segment-" * 30

_STUB = """<script>
const STATE_FIXTURE = %s;
window.__archiveRequests = [];
window.fetch = async (url) => {
  const requested = String(url);
  if (requested.startsWith('/api/archive')) window.__archiveRequests.push(requested);
  if (requested.startsWith('/api/archive')) return {ok: true, json: async () => ({cards: STATE_FIXTURE.cards.filter(c => c.status === 'done')})};
  return {ok: true, json: async () => STATE_FIXTURE};
};
window.EventSource = class { addEventListener() {} };
window.setInterval = () => 0;
</script>
"""

_PROBE = """<script>
setTimeout(() => {
  setActiveView('board');
  const boardColumns = [...document.querySelectorAll('.k-col')];
  const firstCard = document.querySelector('.k-card');
  if (firstCard) firstCard.click();
  const boardClickWorked = !document.getElementById('boardView').classList.contains('hidden') ? false : location.hash === '#focus';
  setActiveView('history');
  const historyShown = !!document.querySelector('.hist-table');
  if (document.getElementById('archiveKind')) { ARCHIVE_FILTER.kind = 'FEAT'; document.getElementById('archiveKind').value = 'FEAT'; }
  if (document.getElementById('archiveProject')) { ARCHIVE_FILTER.project = 'hugin'; document.getElementById('archiveProject').value = 'hugin'; }
  if (document.getElementById('archiveSearch')) { ARCHIVE_FILTER.q = 'HUG'; document.getElementById('archiveSearch').value = 'HUG'; }
  fetchArchive();
  const activeView = document.querySelector('.view-root:not(.hidden)');
  const detail = document.querySelector('.detail');
  const queueGroups = {};
  let queueGroup = null;
  for (const node of document.querySelectorAll('#queuePane > *')) {
    if (node.classList.contains('q-group-title')) {
      queueGroup = node.querySelector(':scope > span')?.textContent.trim() || null;
      queueGroups[queueGroup] = [];
    } else if (queueGroup && node.classList.contains('q-item')) {
      queueGroups[queueGroup].push({text: node.textContent, nested: node.classList.contains('q-subcard'), parentBadges: [...node.querySelectorAll('.parent-badge')].map(n => n.textContent.trim())});
    }
  }
  // Content of a box that scrolls on its own (code block, table) is reachable, so it is not clipped.
  const scrolls = node => {
    for (let p = node.parentElement; p && p !== detail; p = p.parentElement) {
      if (['auto', 'scroll'].includes(getComputedStyle(p).overflowX)) return true;
    }
    return false;
  };
  const limit = Math.min(window.innerWidth, detail?.getBoundingClientRect().right || window.innerWidth) + %s;
  const clipped = [...document.querySelectorAll('.detail *')]
    .filter(n => n.getClientRects().length && !scrolls(n) && n.getBoundingClientRect().right > limit)
    .map(n => `${n.tagName}.${n.className} ${n.textContent.slice(0, 40)}`);
  const box = s => document.querySelector(s).getBoundingClientRect();
  const buttons = [...document.querySelectorAll('.detail-head .detail-actions .btn')];
  document.body.dataset.probe = JSON.stringify({
    innerWidth: window.innerWidth,
    pageScrollWidth: document.documentElement.scrollWidth,
    detailScrollWidth: detail.scrollWidth,
    detailClientWidth: detail.clientWidth,
    drawerWidth: (document.querySelector('.drawer')?.getBoundingClientRect().width || 0),
    drawerScrollWidth: (document.querySelector('.drawer')?.scrollWidth || 0),
    drawerClientWidth: (document.querySelector('.drawer')?.clientWidth || 0),
    clipped,
    actionsTop: box('.detail-head .detail-actions').top,
    headingBottom: Math.max(box('.detail-title').bottom, box('.detail-head .q-id').bottom),
    buttonCenters: buttons.map(b => { const r = b.getBoundingClientRect(); return r.top + r.height / 2; }),
    boardColumns: boardColumns.map(n => n.dataset.column),
    boardClickWorked,
    historyShown,
    archiveFilters: window.__archiveRequests.some(url => url.includes('kind=')) && window.__archiveRequests.some(url => url.includes('project=')) && window.__archiveRequests.some(url => url.includes('q=')),
    activeScrollWidth: activeView?.scrollWidth || 0,
    activeClientWidth: activeView?.clientWidth || 0,
    queueGroups,
    deepReviewButtons: [...document.querySelectorAll('.detail-actions .btn')]
      .filter(b => b.textContent.trim() === 'Deep Review').length,
  });
}, 500);
</script>
"""


def _browser() -> str | None:
    override = os.environ.get("HUGIN_CHROME")
    if override:
        return override
    for name in ("google-chrome", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return MACOS_CHROME if Path(MACOS_CHROME).exists() else None


@given("a board with cards in every lifecycle column", target_fixture="state")
def multi_view_state() -> dict[str, Any]:
    cards=[]
    specs=[('HUG-1','awaiting_approval','FEAT'),('HUG-2','running','BUG'),('HUG-3','needs_review','REVIEW'),('HUG-4','blocked','RCA'),('HUG-5','done','CHORE')]
    for card_id,status,kind in specs:
        cards.append({'id':card_id,'title':f'{kind} card','priority':'P1','status':status,'kind':kind,'preset':'standard','isolation':'ovnfs_mergeable','updated_at':1766542440,'description':'Brief','timeline':[],'result':{'failed':False,'exit_code':0,'commit_sha':'abc1234','summary':'ok'}})
    return {'cards':cards,'presets':[],'prompts':[],'isolations':[],'dnd_mode':False,'projects':[{'id':'hugin'}]}

@given("an archive containing cards for multiple kinds and projects", target_fixture="state")
def archive_state() -> dict[str, Any]:
    return multi_view_state()

@given(parsers.parse("a selected card with status {status}"), target_fixture="state")
def selected_status_state(status: str) -> dict[str, Any]:
    card = {
        "id": "HUG-1", "title": "Status fixture", "priority": "P1", "status": status,
        "kind": "REVIEW", "preset": "standard", "isolation": "ovnfs_mergeable",
        "updated_at": 1.0, "description": "Status fixture", "timeline": [],
        "result": {"failed": False, "exit_code": 0, "commit_sha": "abc1234", "summary": "ok"},
    }
    return {"cards": [card], "presets": [], "prompts": [], "isolations": [], "dnd_mode": False, "open_drawer": True}


@given("a selected card with a markdown report", target_fixture="state")
def markdown_drawer_state() -> dict[str, Any]:
    card = {
        "id": "HUG-1", "title": "Document drawer", "priority": "P1", "status": "needs_review",
        "kind": "FEAT", "preset": "standard", "isolation": "ovnfs_mergeable", "updated_at": 1.0,
        "last_output_path": "/logs/HUG-1/report.md", "description": "A crisp brief",
        "timeline": [], "result": {"failed": False, "exit_code": 0, "commit_sha": "abc1234", "summary": "ok"},
    }
    return {"cards": [card], "presets": [], "prompts": [], "isolations": [], "dnd_mode": False, "open_drawer": True}

@given("a selected card with long commands, URLs, paths and a long brief", target_fixture="state")
def long_content_state() -> dict[str, Any]:
    brief = f"Fix {LONG_URL}\n\n`{LONG_COMMAND}`\n\n```\n{LONG_COMMAND}\n```\n\n| path | url |\n| - | - |\n| {LONG_TOKEN} | {LONG_URL} |\n"
    note = f"Branch hugin/{LONG_TOKEN} pushed, see {LONG_URL} after `{LONG_COMMAND}`"
    card = {
        "id": "HUG-1",
        "title": f"Fix clipping in {LONG_TOKEN}",
        "priority": "P0",
        "status": "needs_review",
        "preset": "standard",
        "isolation": "ovnfs_mergeable",
        "active_provider": "provider/" + "model" * 20,
        "mergeable": True,
        "updated_at": 1.0,
        "last_output_path": f"/logs/{LONG_TOKEN}",
        "description": brief,
        "description_html": render_markdown(brief),
        "description_long": True,
        "timeline": [{"actor": "Worker " + LONG_TOKEN, "kind": "ai", "trust": "medium", "text": note,
                      "text_html": render_markdown(note)}],
        "result": {
            "failed": False,
            "exit_code": 0,
            "commit_sha": "abc1234" * 10,
            "test_cmd": LONG_COMMAND,
            "summary": note,
            "diff_stat": f" {LONG_TOKEN} | 12 +++++-----",
        },
    }
    return {"cards": [card], "presets": [], "prompts": [], "isolations": [], "dnd_mode": False}


@when(parsers.parse("the dashboard is shown in a {width:d} by 800 window"), target_fixture="layout")
def show_dashboard(state: dict[str, Any], width: int, tmp_path: Path) -> dict[str, Any]:
    browser = _browser()
    if browser is None:
        pytest.skip("Chrome or Chromium is required to measure the layout (set HUGIN_CHROME)")
    # "</" must not terminate the inline fixture script.
    stub = _STUB % json.dumps(state).replace("</", "<\\/")
    page = DASHBOARD_HTML.replace("<script>", stub + "<script>", 1)
    if state.get("open_drawer"):
        page = page.replace("setTimeout(() => {", "setTimeout(() => { openDrawer('HUG-1');", 1)
    page = page.replace("</body>", _PROBE % EDGE_TOLERANCE_PIXELS + "</body>", 1)
    path = tmp_path / "dashboard.html"
    path.write_text(page, encoding="utf-8")
    proc = subprocess.run(
        [
            browser,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            f"--user-data-dir={tmp_path / 'profile'}",
            f"--window-size={width},800",
            f"--virtual-time-budget={SETTLE_VIRTUAL_MILLISECONDS}",
            "--dump-dom",
            path.as_uri(),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=BROWSER_TIMEOUT_SECONDS,
    )
    found = re.search(r'data-probe="([^"]*)"', proc.stdout)
    assert found, proc.stdout[-2000:]
    layout: dict[str, Any] = json.loads(html.unescape(found.group(1)))
    assert layout["innerWidth"] == width
    return layout


def test_done_parent_surfaces_blocked_and_review_children(tmp_path: Path) -> None:
    state = {
        "cards": [
            {"id":"HUG-P","title":"Done parent","priority":"P1","status":"done","kind":"CHORE","preset":"standard","isolation":"ovnfs_mergeable","updated_at":1,"description":"","timeline":[],"result":{"failed":False,"exit_code":0,"commit_sha":"abc","summary":"ok"}},
            {"id":"HUG-B","title":"Blocked child","parent_id":"HUG-P","priority":"P1","status":"blocked","kind":"RCA","preset":"standard","isolation":"ovnfs_mergeable","updated_at":1,"description":"","timeline":[],"result":{"failed":False,"exit_code":0,"commit_sha":"abc","summary":"ok"}},
            {"id":"HUG-R","title":"Review child","parent_id":"HUG-P","priority":"P1","status":"needs_review","kind":"REVIEW","preset":"standard","isolation":"ovnfs_mergeable","updated_at":1,"description":"","timeline":[],"result":{"failed":False,"exit_code":0,"commit_sha":"abc","summary":"ok"}},
        ],
        "presets":[],"prompts":[],"isolations":[],"dnd_mode":False,
    }
    layout = show_dashboard(state, 1280, tmp_path)
    blocked = layout["queueGroups"]["Blocked"]
    review = layout["queueGroups"]["Needs Review"]
    assert any("HUG-B" in item["text"] and "Parent: HUG-P" in item["parentBadges"] for item in blocked)
    assert any("HUG-R" in item["text"] and "Parent: HUG-P" in item["parentBadges"] for item in review)
    assert sum("HUG-B" in item["text"] for item in blocked) == 1
    assert sum("HUG-R" in item["text"] for item in review) == 1
    assert not any(item.get("nested") and ("HUG-B" in item["text"] or "HUG-R" in item["text"]) for item in blocked + review)


@when("the user switches to Board")
def switch_board(layout: dict[str, Any]) -> dict[str, Any]:
    return layout

@then("five vertical kanban columns are rendered")
def five_columns(layout: dict[str, Any]) -> None:
    assert len(layout["boardColumns"]) == 5

@then("clicking a Board card switches to Focus and selects that card")
def board_click(layout: dict[str, Any]) -> None:
    assert layout["boardClickWorked"]

@when("the user switches to History and Archive")
def switch_history(layout: dict[str, Any]) -> dict[str, Any]:
    return layout

@then("the archive ledger is shown")
def archive_shown(layout: dict[str, Any]) -> None:
    assert layout["historyShown"]

@when("the user searches and filters the History and Archive view")
def search_archive(layout: dict[str, Any]) -> dict[str, Any]:
    return layout

@then("the archive API receives kind, project, and q filters")
def archive_filters(layout: dict[str, Any]) -> None:
    assert layout["archiveFilters"]

@then("neither the page nor the active view scrolls horizontally")
def active_view_no_overflow(layout: dict[str, Any]) -> None:
    assert layout["pageScrollWidth"] <= layout["innerWidth"]
    assert layout["activeScrollWidth"] <= layout["activeClientWidth"]

@then("neither the page nor the card detail scrolls horizontally")
def no_horizontal_scroll(layout: dict[str, Any]) -> None:
    assert layout["pageScrollWidth"] <= layout["innerWidth"]
    assert layout["detailScrollWidth"] <= layout["detailClientWidth"]


@then("no control or text is cut off at the right edge")
def nothing_clipped(layout: dict[str, Any]) -> None:
    assert layout["clipped"] == []


@when("the document drawer is opened")
def document_drawer_opened(layout: dict[str, Any]) -> dict[str, Any]:
    return layout

@then(parsers.parse("Deep Review button visibility is {visibility}"))
def deep_review_visibility(layout: dict[str, Any], visibility: str) -> None:
    count = layout["deepReviewButtons"]
    assert count == (1 if visibility == "present" else 0)


@then("the drawer is 68vw wide with a 1180px maximum")
def drawer_width(layout: dict[str, Any]) -> None:
    assert layout["drawerWidth"] <= 1180
    assert layout["drawerWidth"] == pytest.approx(layout["innerWidth"] * 0.68, abs=EDGE_TOLERANCE_PIXELS)

@then("neither the page nor the drawer scrolls horizontally")
def drawer_no_horizontal_scroll(layout: dict[str, Any]) -> None:
    assert layout["pageScrollWidth"] <= layout["innerWidth"]
    assert layout["drawerScrollWidth"] <= layout["drawerClientWidth"]

@then("the card actions form a horizontal row below the title and metadata")
def actions_below_title(layout: dict[str, Any]) -> None:
    assert layout["actionsTop"] >= layout["headingBottom"]
    # Five actions fit on far fewer lines than one button per line.
    assert len({round(center) for center in layout["buttonCenters"]}) <= 2


# --- Served board: the real server and store, driven by a script inside the page -------------------

SPIKE_REPORT = """## Verdict
Adopt option B.

## Primary Evidence
`src/x.py:10` shows the call.

## Options Matrix
| option | risk |
| - | - |
| B | low |
"""
LONG_HEADING = "Rollback plan for " + "very_long_module_name_" * 12
REVIEW_REPORT = """## Actionable findings

### [Low] Stale comment
- **Location:** `a.py:3`

### Race on retry
- **Location:** `b.py:9`
- **Severity:** High

## High-Risk Evidence Certificate
Premise: retries are exclusive.
"""
CLEAN_REPORT = """## Actionable findings

No actionable findings.
"""
RCA_REPORT = """## Symptom
Requests time out.

## Root Cause
The pool is never released.

## Evidence
`pool.py:42` returns early.
"""


class _MergeOnlyRunner:
    """Runner double: reports mergeable checkouts and never starts a worker."""

    on_update = None

    def is_mergeable(self, card: Card) -> bool:
        return (
            card.status == CardStatus.NEEDS_REVIEW
            and card.isolation == "mergeable"
            and bool(card.active_checkout_path)
        )

    def dispatch_unclaimed_running_cards(self) -> int:
        return 0


@dataclass
class Board:
    store: BoardStore
    server: HuginHTTPServer
    tmp_path: Path
    state: dict[str, Any]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"


def _seed(store: BoardStore, tmp_path: Path, review: ReviewSettings) -> None:
    def add(card_id: str, title: str, playbook: str, **fields: Any) -> None:
        fields.setdefault("status", CardStatus.RUNNING)
        store.create_card(card_id=card_id, title=title, inject_prompt=f"prompts/{playbook}.md", **fields)

    def finish(card_id: str, report: str = "", *, checkout: bool = False, **evidence: Any) -> None:
        if checkout:
            store.set_active_workspace(card_id, checkout_path=str(tmp_path), provider="ovnfs")
        if report:
            path = tmp_path / f"{card_id}.md"
            path.write_text(report, encoding="utf-8")
            store.set_output_path(card_id, str(path))
        store.submit_evidence(
            card_id=card_id,
            commit_sha="abc1234",
            test_cmd="pytest -q",
            exit_code=0,
            summary=f"summary of {card_id}",
            **evidence,
        )

    decision = {
        "category": "assumption",
        "choice": "Option B",
        "alternatives": "Option A",
        "reason": "Smaller",
        "risk": "Low",
        "needs_human_ack": True,
    }
    add("HUG-1", "Compare cache options", "research")
    finish("HUG-1", f"{SPIKE_REPORT}\n## {LONG_HEADING}\nRevert.\n", diff_stat=" src/x.py | 2 +-", decisions=[decision])
    add("HUG-2", "Explore rollout", "research")
    finish("HUG-2", SPIKE_REPORT)
    waiting = CardStatus.AWAITING_APPROVAL
    add("HUG-3", "Spike follow-up one", "research", parent_id="HUG-2", status=waiting)
    add("HUG-4", "Spike follow-up two", "research", parent_id="HUG-2", status=waiting, depends_on_ids=["HUG-3"])
    add("HUG-5", "Ship the importer", "orchestrate")
    finish("HUG-5")
    add("HUG-6", 'Add "parser" [v2] <b>', "implement", parent_id="HUG-5")
    finish("HUG-6", checkout=True)
    add("HUG-7", "Add writer", "implement", parent_id="HUG-5", status=waiting)
    add("HUG-8", "Verify importer", "verifier", parent_id="HUG-5", status=waiting, depends_on_ids=["HUG-7"])
    store.create_review_card("HUG-6", review)  # HUG-9
    add("HUG-10", "Add retry budget", "implement")
    finish("HUG-10", checkout=True)
    store.create_review_card("HUG-10", review)  # HUG-11
    finish("HUG-11", REVIEW_REPORT)
    store.create_review_card("HUG-10", review, debate=True)  # HUG-12
    finish("HUG-12", CLEAN_REPORT)
    add("HUG-13", "Why do requests time out", "rca")
    finish("HUG-13", RCA_REPORT)
    add("HUG-14", "RCA already queued", "rca", isolation="mergeable")
    finish("HUG-14", checkout=True)
    store.begin_merge("HUG-14")


@given("a served board with cards of every card type", target_fixture="board")
def served_board(tmp_path: Path) -> Iterator[Board]:
    review = ReviewSettings(mode="on_demand", models=["provider/one", "provider/two"])
    store = BoardStore(tmp_path / "board.sqlite", config_dir=repo_defaults_dir())
    _seed(store, tmp_path, review)
    server = HuginHTTPServer(
        ("127.0.0.1", 0),
        store=store,
        runner=_MergeOnlyRunner(),  # type: ignore[arg-type]
        config_dir=repo_defaults_dir(),
        settings=RuntimeSettings(review=review),
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield Board(store=store, server=server, tmp_path=tmp_path, state={})
    server.shutdown()
    server.server_close()


_PAGE_HELPERS = """<script>
window.EventSource = class { addEventListener() {} };
window.setInterval = () => 0;
</script>
"""

_PAGE_SCRIPT = """<script>
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const until = async predicate => {
  for (let attempt = 0; attempt < 100; attempt++) { const found = predicate(); if (found) return found; await sleep(50); }
  throw new Error('condition not reached: ' + predicate);
};
const $ = selector => document.querySelector('#detailPane ' + selector);
const $$ = selector => [...document.querySelectorAll('#detailPane ' + selector)];
const text = node => node ? node.textContent.replace(/\\s+/g, ' ').trim() : '';
const buttons = () => $$('button').map(text);
const select = async id => { await until(() => STATE); SELECTED_ID = id; renderAll(); };
const press = label => {
  const button = $$('button').find(b => text(b).includes(label));
  if (!button) throw new Error('no button ' + label + ' in ' + buttons().join(' | '));
  button.click();
};
(async () => {
  let out;
  try { await until(() => STATE); out = await (async () => { %s })(); }
  catch (error) { out = {error: String(error.stack || error)}; }
  document.body.dataset.probe = JSON.stringify(out);
})();
</script>
"""


def _run_in_page(board: Board, script: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    browser = _browser()
    if browser is None:
        pytest.skip("Chrome or Chromium is required to drive the dashboard (set HUGIN_CHROME)")
    # The server reads the module attribute per request, so the page it serves carries the script.
    assert (STATIC_DIR / "mermaid.min.js").exists()
    page = DASHBOARD_HTML.replace("<script>", _PAGE_HELPERS + "<script>", 1)
    page = page.replace("</body>", _PAGE_SCRIPT.replace("%s", script) + "</body>", 1)
    monkeypatch.setattr(hugin.server, "DASHBOARD_HTML", page)
    proc = subprocess.run(
        [
            browser,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            f"--user-data-dir={board.tmp_path / 'profile'}",
            "--window-size=1280,900",
            f"--virtual-time-budget={SCRIPT_VIRTUAL_MILLISECONDS}",
            "--dump-dom",
            board.url + "/",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=BROWSER_TIMEOUT_SECONDS,
    )
    found = re.search(r'data-probe="([^"]*)"', proc.stdout)
    assert found, proc.stdout[-2000:]
    result: dict[str, Any] = json.loads(html.unescape(found.group(1)))
    assert "error" not in result, result["error"]
    return result


@when("the state API is read")
def read_state(board: Board) -> None:
    with urlopen(board.url + "/api/state") as response:
        board.state.update(json.load(response))


@then("it lists every card type with its dashboard template")
def state_lists_card_types(board: Board) -> None:
    types = board.state["card_types"]
    assert {name: spec["ui_template"] for name, spec in types.items()} == {
        "SPIKE": "spike",
        "ORCH": "orch",
        "FEAT": "code",
        "CHORE": "code",
        "RCA": "rca",
        "REVIEW": "review",
        "VERIFIER": "review",
    }
    assert types["SPIKE"]["playbook"] == "prompts/research.md"
    assert types["REVIEW"]["tools"] == ["read", "grep", "glob"]
    templates = {c["id"]: c["ui_template"] for c in board.state["cards"]}
    assert (templates["HUG-1"], templates["HUG-5"], templates["HUG-10"]) == ("spike", "orch", "code")
    assert (templates["HUG-13"], templates["HUG-11"]) == ("rca", "review")


_WALK_SCRIPT = """
const seen = {};
const facts = () => ({
  text: text(document.getElementById('detailPane')),
  buttons: buttons(),
  mergeBanner: !!$('.merge-banner'),
  diffStat: !!$('.diff-stat'),
  graph: !!$('.dag-block'),
  overflow: document.getElementById('detailPane').scrollWidth - document.getElementById('detailPane').clientWidth,
});
const graph = async () => { await until(() => $('.dag-block g.node')); return $$('.dag-block g.node').map(text); };

await select('HUG-1');
await until(() => $('.spike-report .md h2'));
seen.spike = {...facts(), chips: $$('.toc-chip').map(text), headings: $$('.spike-report .md h2').map(text),
  exits: $$('.detail-actions [data-exit]').map(b => b.dataset.exit), verdict: text($('.spike-verdict'))};
$$('.toc-chip')[2].click();
const chipTarget = $$('.spike-report .md h2')[2].getBoundingClientRect();
seen.spike.chipScrolled = chipTarget.top >= 0 && chipTarget.top < window.innerHeight;

await select('HUG-2');
seen.nested = {nodes: await graph(), ...facts()};

await select('HUG-5');
seen.orch = {nodes: await graph(), ...facts(), preview: text($('.dag-preview'))};

await select('HUG-10');
await until(() => /High/.test(text($('.detail-head .verdict'))) && $$('.detail-head .verdict').length === 2 && /No actionable/.test(text($('.detail-head'))));
const verdicts = $$('.detail-head .verdict');
const merge = $$('.detail-actions button').find(b => text(b).includes('Merge & Done'));
seen.code = {...facts(), verdicts: verdicts.map(text),
  above: !!merge && verdicts.every(v => v.getBoundingClientRect().bottom <= merge.getBoundingClientRect().top)};

await select('HUG-13');
await until(() => $('.rca-root-cause .md'));
seen.rca = {...facts(), rootCause: text($('.rca-root-cause')), evidence: text($('.rca-evidence'))};

await select('HUG-14');
seen.queuedRca = facts();

await select('HUG-11');
await until(() => $('.finding-group'));
seen.review = {...facts(), verdict: text($('.detail-head .verdict')),
  groups: $$('.finding-group').map(g => [g.dataset.severity, [...g.querySelectorAll('.finding-title')].map(text)]),
  debate: text($('.debate'))};
return seen;
"""


@when("each card is selected in a real browser", target_fixture="seen")
def walk_cards(board: Board, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return _run_in_page(board, _WALK_SCRIPT, monkeypatch)


def _has(labels: list[str], wanted: str) -> bool:
    return any(wanted in label for label in labels)


@then("the spike card shows its verdict and inline report with section chips and three exits")
def spike_template(seen: dict[str, Any]) -> None:
    spike = seen["spike"]
    assert "summary of HUG-1" in spike["verdict"] and "Option B" in spike["verdict"]
    assert spike["headings"] == ["Verdict", "Primary Evidence", "Options Matrix", LONG_HEADING]
    assert spike["chips"] == spike["headings"]
    # No template, however long its headings or labels, widens the detail pane.
    assert {name: card["overflow"] for name, card in seen.items()} == dict.fromkeys(seen, 0)
    assert spike["chipScrolled"]
    assert spike["exits"] == ["takeover", "accept", "spawn"]
    assert not spike["graph"]
    assert "Approve All Waiting" not in spike["text"]


@then("the spike card hides merge and diff controls")
def spike_hides_merge(seen: dict[str, Any]) -> None:
    spike = seen["spike"]
    assert not spike["diffStat"] and not spike["mergeBanner"]
    assert not _has(spike["buttons"], "Merge") and "src/x.py |" not in spike["text"]


@then("the spike card with subtasks shows the task graph and Approve All Waiting")
def nested_spike(seen: dict[str, Any]) -> None:
    nested = seen["nested"]
    assert len(nested["nodes"]) == 3
    assert _has(nested["buttons"], "Approve All Waiting (2)")
    assert "Adopt option B" in nested["text"]


@then("the orchestrator card shows the task graph with review badges")
def orch_template(seen: dict[str, Any]) -> None:
    orch = seen["orch"]
    nodes = orch["nodes"]
    assert len(nodes) == 4  # root and three subtasks; the review is a badge, not a node
    badged = [n for n in nodes if "HUG-9" in n]
    assert len(badged) == 1 and "HUG-6" in badged[0] and "review" in badged[0]
    # Card titles are graph labels verbatim, never markup or mermaid syntax.
    assert 'Add "parser" [v2] <b>' in badged[0]
    assert _has(orch["buttons"], "Approve All Waiting (2)")
    assert "HUG-7" in orch["preview"]  # the first waiting child is previewed by default


@then("the implementation card shows the linked review verdicts above Merge & Done")
def code_template(seen: dict[str, Any]) -> None:
    code = seen["code"]
    first, second = code["verdicts"]
    assert "HUG-11" in first and "1 High" in first and "1 Low" in first
    assert "HUG-12" in second and "No actionable findings" in second
    assert code["above"]


@then("the RCA card highlights root cause and evidence and offers a fix card")
def rca_template(seen: dict[str, Any]) -> None:
    rca = seen["rca"]
    assert "The pool is never released." in rca["rootCause"]
    assert "pool.py:42" in rca["evidence"] and "Requests time out" not in rca["evidence"]
    assert _has(rca["buttons"], "Spawn Fix Card (BUG)")
    assert not _has(rca["buttons"], "Merge & Done")


@then("an RCA card never shows the merge banner")
def rca_without_banner(seen: dict[str, Any]) -> None:
    assert not seen["rca"]["mergeBanner"] and not seen["queuedRca"]["mergeBanner"]
    assert "merging" in seen["queuedRca"]["text"]


@then("the review card shows a verdict banner, findings grouped by severity and the 2nd model debate")
def review_template(seen: dict[str, Any]) -> None:
    review = seen["review"]
    assert "1 High" in review["verdict"] and "1 Low" in review["verdict"]
    # "High-Risk Evidence Certificate" is a section, not a finding.
    assert review["groups"] == [["High", ["Race on retry"]], ["Low", ["Stale comment"]]]
    assert "HUG-12" in review["debate"] and "No actionable findings" in review["debate"]
    assert _has(review["buttons"], "2nd Model Debate") and not _has(review["buttons"], "Deep Review")


_GRAPH_SCRIPT = """
await select('HUG-5');
const node = await until(() => $('.dag-block g.node[data-card-id="HUG-6"]'));
node.dispatchEvent(new MouseEvent('click', {bubbles: true}));
await until(() => /HUG-6/.test(text($('.dag-preview'))));
const picked = await until(() => $('.dag-block g.node.dag-picked'));
const out = {preview: text($('.dag-preview')), picked: picked.dataset.cardId};
press('Approve All Waiting (2)');
await until(() => STATE.cards.every(c => c.parent_id !== 'HUG-5' || c.status !== 'awaiting_approval'));
await until(() => $('.approve-all').disabled);
press('Open card');
await until(() => SELECTED_ID === 'HUG-6');
return out;
"""


@when("a graph node is clicked and then Approve All Waiting", target_fixture="graph")
def click_graph(board: Board, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return _run_in_page(board, _GRAPH_SCRIPT, monkeypatch)


@then("the clicked child is previewed")
def child_previewed(graph: dict[str, Any]) -> None:
    assert graph["picked"] == "HUG-6"
    assert "summary of HUG-6" in graph["preview"]


@then("every waiting child of that card is approved")
def children_approved(board: Board) -> None:
    statuses = {c.id: c.status for c in board.store.list_cards()}
    assert statuses["HUG-7"] == CardStatus.RUNNING
    assert statuses["HUG-8"] == CardStatus.BLOCKED  # approved, waiting for its dependency
    # Waiting children of another card are untouched.
    assert statuses["HUG-3"] == CardStatus.AWAITING_APPROVAL


_SPAWN_SCRIPT = """
await select('HUG-1');
press('Spawn Next Card');
const title = await until(() => document.getElementById('spawnTitle'));
title.value = 'Implement option B';
title.dispatchEvent(new Event('input'));
document.getElementById('spawnPlaybook').value = 'prompts/orchestrate.md';
document.getElementById('spawnPlaybook').dispatchEvent(new Event('change'));
press('Create card');
await until(() => SELECTED_ID !== 'HUG-1');
await select('HUG-13');
press('Spawn Fix Card (BUG)');
await until(() => SELECTED_ID !== 'HUG-13');
return {};
"""


@when("a next card is spawned from the spike and a fix card from the RCA")
def spawn_cards(board: Board, monkeypatch: pytest.MonkeyPatch) -> None:
    _run_in_page(board, _SPAWN_SCRIPT, monkeypatch)


@then("both new cards wait for approval and depend on their source card")
def spawned_cards(board: Board) -> None:
    cards = {c.title: c for c in board.store.list_cards()}
    follow_up = cards["Implement option B"]
    assert (follow_up.depends_on_ids, follow_up.kind) == (["HUG-1"], "ORCH")
    fix = cards["Fix: Why do requests time out"]
    assert (fix.depends_on_ids, fix.kind) == (["HUG-13"], "BUG")
    for card in (follow_up, fix):
        assert card.status == CardStatus.AWAITING_APPROVAL
        assert "HUG-1" in card.description


_CONTRAST_SCRIPT = """
applyTheme('%s');
const channels = color => { const n = color.match(/[\\d.]+/g).map(Number); return [n[0], n[1], n[2], n[3] ?? 1]; };
const blend = (top, under) => under.map((c, i) => i < 3 ? top[i] * top[3] + c * (1 - top[3]) : 1);
const backdrop = node => {
  const layers = [];
  for (let p = node; p; p = p.parentElement) layers.push(channels(getComputedStyle(p).backgroundColor));
  return layers.reverse().reduce((under, layer) => blend(layer, under), [255, 255, 255, 1]);
};
const luminance = rgb => {
  const [r, g, b] = rgb.slice(0, 3).map(v => { const c = v / 255; return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4; });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};
const unreadable = new Set();
let measured = 0;
const measure = () => {
  for (const node of document.querySelectorAll('button, .btn, .pill, .verdict, .verdict *')) {
    if (!node.getClientRects().length || !node.textContent.trim()) continue;
    measured++;
    const under = backdrop(node);
    const pair = [luminance(blend(channels(getComputedStyle(node).color), under)), luminance(under)].sort((a, b) => b - a);
    const ratio = (pair[0] + 0.05) / (pair[1] + 0.05);
    if (ratio < %s) unreadable.add(`${node.className || node.tagName} "${text(node).slice(0, 30)}" ${ratio.toFixed(2)}`);
  }
};
for (const card of STATE.cards) {
  await select(card.id);
  await sleep(100);
  measure();
}
for (const view of ['board', 'history']) {
  setActiveView(view);
  await sleep(100);
  measure();
}
return {theme: document.documentElement.dataset.theme, measured, unreadable: [...unreadable]};
"""


@when(parsers.parse("every card is inspected in the {theme} theme"), target_fixture="contrast")
def inspect_contrast(board: Board, theme: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    result = _run_in_page(board, _CONTRAST_SCRIPT % (theme, READABLE_CONTRAST), monkeypatch)
    assert result["theme"] == theme
    return result


@then("no button or badge text falls below the readable contrast ratio")
def readable(contrast: dict[str, Any]) -> None:
    assert contrast["measured"] > 100
    assert contrast["unreadable"] == []
