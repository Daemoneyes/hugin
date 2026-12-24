"""E2E: lay the dashboard out in headless Chrome and measure the card detail for horizontal clipping."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from hugin.report import render_markdown
from hugin.server import DASHBOARD_HTML

scenarios("../features/dashboard_layout.feature")

BROWSER_TIMEOUT_SECONDS = 20
# Virtual time granted to the page to fetch the stubbed state and render before the DOM is dumped.
SETTLE_VIRTUAL_MILLISECONDS = 1000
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
