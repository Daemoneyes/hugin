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
window.fetch = async () => ({ok: true, json: async () => STATE_FIXTURE});
window.EventSource = class { addEventListener() {} };
window.setInterval = () => 0;
</script>
"""

_PROBE = """<script>
setTimeout(() => {
  const detail = document.querySelector('.detail');
  // Content of a box that scrolls on its own (code block, table) is reachable, so it is not clipped.
  const scrolls = node => {
    for (let p = node.parentElement; p && p !== detail; p = p.parentElement) {
      if (['auto', 'scroll'].includes(getComputedStyle(p).overflowX)) return true;
    }
    return false;
  };
  const limit = Math.min(window.innerWidth, detail.getBoundingClientRect().right) + %s;
  const clipped = [...document.querySelectorAll('.topbar *, .detail *')]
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
  });
}, 100);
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
