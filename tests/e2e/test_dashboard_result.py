"""E2E: run the dashboard's own script under Node and inspect the rendered card detail."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from hugin.server import DASHBOARD_HTML

NODE_TIMEOUT_SECONDS = 20


def test_dashboard_loads_offline_mermaid_and_defines_render_fallback() -> None:
    assert '<script src="/static/mermaid.min.js"></script>' in DASHBOARD_HTML
    assert "function renderMermaidIn(root)" in DASHBOARD_HTML
    assert "startOnLoad: false" in DASHBOARD_HTML
    assert "securityLevel: 'strict'" in DASHBOARD_HTML
    assert '<pre class="mermaid-error"><code>' in DASHBOARD_HTML
    assert ".mermaid-block" in DASHBOARD_HTML
    assert ".mermaid-error" in DASHBOARD_HTML
    assert ".callout" in DASHBOARD_HTML

# Just enough DOM for the dashboard script: elements are plain bags of properties.
_HARNESS = """
const elements = {};
const element = () => ({innerHTML: '', textContent: '', style: {}, className: '', classList: {add() {}, remove() {}}, contains: () => false, dataset: {}, setAttribute() {}, querySelectorAll: () => [], focus() {}});
for (const id of ['detailPane','inboxSection','queuePane','dndBtn','sseLabel','themeBtn','toast','docDrawer','drawerBg','drawerTitle','drawerToc','drawerBody','drawerFoot','drawerRawBtn']) elements[id] = element();
const eventTarget = {addEventListener() {}, removeEventListener() {}};
globalThis.document = {getElementById: id => elements[id] ??= element(), activeElement: null, documentElement: element(), addEventListener() {}, querySelectorAll: () => []};
globalThis.window = {setInterval: () => 0, __t: 0};
globalThis.localStorage = {getItem: () => null, setItem() {}};
globalThis.EventSource = class { addEventListener() {} };
globalThis.setInterval = () => 0;
const INPUT = JSON.parse(require('fs').readFileSync(0, 'utf8'));
globalThis.fetch = async url => ({ok: true, json: async () => url === '/api/state' ? INPUT.state : INPUT.report});
const settle = () => new Promise(resolve => setImmediate(() => setImmediate(resolve)));
"""

_SCENARIO = """
(async () => {
  await refreshState();
  await settle();
  const detail = () => elements.detailPane.innerHTML;
  const collapsed = detail();
  toggleReport('HUG-1');
  await settle();
  const expanded = detail();
  toggleRawReport('HUG-1');
  process.stdout.write(JSON.stringify({collapsed, expanded, raw: detail()}));
})();
"""


def test_e2e_report_is_shown_once_collapsed_expanded_and_raw(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute the dashboard script")
    script = DASHBOARD_HTML.split("<script>", 1)[1].split("</script>", 1)[0]
    runner = tmp_path / "dashboard.js"
    runner.write_text(_HARNESS + script + _SCENARIO, encoding="utf-8")
    card = {
        "id": "HUG-1",
        "title": "Review me",
        "priority": "P1",
        "status": "needs_review",
        "preset": "standard",
        "isolation": "ovnfs_mergeable",
        "updated_at": 1.0,
        "last_output_path": "/logs/HUG-1/1.md",
        "timeline": [{"actor": "Worker Output", "kind": "ai", "trust": "medium", "text": "Ready for review: ok"}],
        "result": {
            "failed": False,
            "exit_code": 0,
            "commit_sha": "abc1234",
            "test_cmd": "pytest -q",
            "summary": "SUMMARY-LINE",
            "diff_stat": "1 file changed",
        },
    }
    state = {"cards": [card], "presets": [], "prompts": [], "isolations": [], "dnd_mode": False}
    report = {"ok": True, "content": "# RAW-MARKER", "html": "<h1>RENDERED-MARKER</h1>"}

    proc = subprocess.run(
        [node, str(runner)],
        input=json.dumps({"state": state, "report": report}),
        capture_output=True,
        text=True,
        check=False,
        timeout=NODE_TIMEOUT_SECONDS,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)

    for gate in ("SUMMARY-LINE", "exit 0", "abc1234", "pytest -q", "1 file changed"):
        assert gate in out["collapsed"]
    assert "MARKER" not in out["collapsed"]
    assert out["expanded"].count("RENDERED-MARKER") == 1
    assert "RAW-MARKER" not in out["expanded"]
    assert out["raw"].count("RAW-MARKER") == 1
    assert "RENDERED-MARKER" not in out["raw"]
    # The result sits above the timeline, and the timeline never embeds the report.
    timeline = out["expanded"].split('class="timeline"', 1)[1]
    assert "MARKER" not in timeline and "Ready for review: ok" in timeline


_DECISION_SCENARIO = """
(async () => {
  await refreshState();
  await settle();
  process.stdout.write(JSON.stringify({detail: elements.detailPane.innerHTML}));
})();
"""


def test_e2e_decision_cards_render_fields_pills_and_ack_highlight(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute the dashboard script")
    script = DASHBOARD_HTML.split("<script>", 1)[1].split("</script>", 1)[0]
    runner = tmp_path / "dashboard_decisions.js"
    runner.write_text(_HARNESS + script + _DECISION_SCENARIO, encoding="utf-8")
    card = {
        "id": "HUG-1",
        "title": "Review decisions",
        "priority": "P1",
        "status": "needs_review",
        "preset": "standard",
        "isolation": "ovnfs_mergeable",
        "updated_at": 1.0,
        "timeline": [],
        "decisions": [
            {
                "category": "behavior_boundary",
                "choice": "Keep the existing API",
                "alternatives": "Introduce a new endpoint",
                "reason": "Avoids a broad migration",
                "risk": "Legacy callers may remain",
                "needs_human_ack": True,
            },
            {
                "category": "reuse_vs_new",
                "choice": "Reuse the current card",
                "alternatives": "Create another sub-card",
                "reason": "The UI owns rendering",
                "risk": "Low",
                "needs_human_ack": False,
            },
        ],
        "result": {
            "failed": False,
            "exit_code": 0,
            "commit_sha": "abc1234",
            "test_cmd": "pytest -q",
            "summary": "SUMMARY-LINE",
        },
    }
    state = {"cards": [card], "presets": [], "prompts": [], "isolations": [], "dnd_mode": False}

    proc = subprocess.run(
        [node, str(runner)],
        input=json.dumps({"state": state, "report": {"ok": True, "content": "", "html": ""}}),
        capture_output=True,
        text=True,
        check=False,
        timeout=NODE_TIMEOUT_SECONDS,
    )
    assert proc.returncode == 0, proc.stderr
    detail = json.loads(proc.stdout)["detail"]

    assert "Decisions &amp; Tradeoffs (2)" in detail
    assert '<code>D1</code>' in detail
    assert '<code>D2</code>' in detail
    assert "behavior_boundary" in detail
    assert "reuse_vs_new" in detail
    assert "Keep the existing API" in detail
    assert "Introduce a new endpoint" in detail
    assert "Avoids a broad migration" in detail
    assert "Legacy callers may remain" in detail
    assert "decision-card needs-ack" in detail
    assert "ack req" in detail
    assert "ok" in detail
    assert "<table" not in detail


_SCENARIO_MARKDOWN = """
(async () => {
  await refreshState();
  await settle();
  const detail = () => elements.detailPane.innerHTML;
  const collapsed = detail();
  toggleBrief('HUG-1');
  await settle();
  const expanded = detail();
  process.stdout.write(JSON.stringify({collapsed, expanded}));
})();
"""


def test_e2e_detail_renders_safe_markdown_and_collapses_long_brief(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute the dashboard script")
    script = DASHBOARD_HTML.split("<script>", 1)[1].split("</script>", 1)[0]
    runner = tmp_path / "dashboard_markdown.js"
    runner.write_text(_HARNESS + script + _SCENARIO_MARKDOWN, encoding="utf-8")
    card = {
        "id": "HUG-1",
        "title": "Markdown detail",
        "priority": "P1",
        "status": "needs_review",
        "preset": "standard",
        "isolation": "ovnfs_mergeable",
        "updated_at": 1.0,
        "description": "# Raw brief",
        "description_html": "<p><strong>bold</strong> <a href=\"https://example.com/brief\">docs</a></p>",
        "description_long": True,
        "timeline": [{
            "actor": "Worker",
            "kind": "ai",
            "trust": "medium",
            "text": "raw timeline",
            "text_html": "<table><tbody><tr><td><code>x</code></td></tr></tbody></table><pre><code>&lt;script&gt;safe&lt;/script&gt;</code></pre><p><a href=\"https://example.com/timeline\">docs</a></p>",
        }],
    }
    state = {"cards": [card], "presets": [], "prompts": [], "isolations": [], "dnd_mode": False}

    proc = subprocess.run(
        [node, str(runner)],
        input=json.dumps({"state": state, "report": {"ok": True, "content": "", "html": ""}}),
        capture_output=True,
        text=True,
        check=False,
        timeout=NODE_TIMEOUT_SECONDS,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)

    assert 'brief-clamped' in out["collapsed"]
    assert "Show full brief ▾" in out["collapsed"]
    assert 'class="brief md"' in out["expanded"]
    assert "Collapse brief ▴" in out["expanded"]
    assert "<strong>bold</strong>" in out["collapsed"]
    assert "<table>" in out["collapsed"]
    assert "<pre><code>" in out["collapsed"]
    assert "<script" not in out["collapsed"]
