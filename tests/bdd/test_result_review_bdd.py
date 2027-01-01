"""BDD step definitions for the dashboard Result / Review card."""

from __future__ import annotations

import http.client
import json
import re
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from hugin.config import ReviewSettings
from hugin.models import TrustLevel
from hugin.server import HuginHTTPServer
from hugin.store import BoardStore

scenarios("../features/result_review.feature")

CARD_ID = "HUG-1"
HOSTILE_REPORT = """# Result <img src=x onerror=alert(1)>

<script>alert('xss')</script>

- **bold** item
- [docs](https://example.com/a_b?x=1&y=2)
- [evil](javascript:alert(1))
- [quoted](https://example.com/"onmouseover="alert(1))

| file | note |
| --- | --- |
| `a.py` | <b>raw</b> |

```html
<script>fenced()</script>
```
"""


@dataclass
class ReviewCtx:
    store: BoardStore
    server: HuginHTTPServer
    tmp_path: Path
    report: dict[str, Any] = field(default_factory=dict)
    state: dict[str, Any] = field(default_factory=dict)
    responses: list[tuple[str, int, dict[str, str], bytes]] = field(default_factory=list)
    review_prompts: dict[str, str] = field(default_factory=dict)

    def raw_get(self, path: str) -> tuple[str, int, dict[str, str], bytes]:
        """GET without any client-side path normalization."""
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1])
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            return path, resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def get(self, path: str) -> dict[str, Any]:
        url = f"http://127.0.0.1:{self.server.server_address[1]}{path}"
        with urllib.request.urlopen(url) as resp:
            out: dict[str, Any] = json.loads(resp.read())
            return out

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_address[1]}{path}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": "http://127.0.0.1"},
            method="POST",
        )
        with urllib.request.urlopen(request) as resp:
            return cast(dict[str, Any], json.loads(resp.read()))

    def result(self) -> dict[str, Any] | None:
        card = next(c for c in self.get("/api/state")["cards"] if c["id"] == CARD_ID)
        result: dict[str, Any] | None = card["result"]
        return result


@pytest.fixture
def review(tmp_path: Path) -> Iterator[ReviewCtx]:
    store = BoardStore(tmp_path / "review.sqlite")
    server = HuginHTTPServer(("127.0.0.1", 0), store=store, config_dir=tmp_path)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    store.create_card(card_id=CARD_ID, title="Review me", description="**Brief**")
    yield ReviewCtx(store=store, server=server, tmp_path=tmp_path)
    server.shutdown()
    server.server_close()


def _ready_for_review(review: ReviewCtx, summary: str, output_path: str = "") -> None:
    review.store.mark_needs_review(
        card_id=CARD_ID, commit_sha="abc1234", test_cmd="pytest", summary=summary, output_path=output_path
    )


@given("a card whose worker report mixes Markdown with hostile HTML and links")
def hostile_report(review: ReviewCtx) -> None:
    path = review.tmp_path / "report.md"
    path.write_text(HOSTILE_REPORT, encoding="utf-8")
    _ready_for_review(review, "done", str(path))


@given(parsers.re(r'a card ready for review with summary "(?P<summary>.*)"'))
def card_with_summary(review: ReviewCtx, summary: str) -> None:
    _ready_for_review(review, summary.replace("\\n", "\n"))


@given("a card that has not run yet")
def fresh_card(review: ReviewCtx) -> None:
    assert review.store.get_card(CARD_ID) is not None


@when("the dashboard requests the report of that card")
def request_report(review: ReviewCtx) -> None:
    review.report = review.get(f"/api/output/{CARD_ID}")


@when("the dashboard requests its state")
def request_state(review: ReviewCtx) -> None:
    review.state = review.get("/api/state")

@given("a card with a hostile Markdown brief and timeline")
def hostile_brief_and_timeline(review: ReviewCtx) -> None:
    card = review.store.get_card(CARD_ID)
    assert card is not None
    card.description = "# Brief <script>brief()</script>\n\n**bold** [docs](https://example.com/doc)"
    review.store._conn.execute("UPDATE cards SET description = ? WHERE id = ?", (card.description, CARD_ID))
    review.store._conn.commit()
    review.store.append_timeline(
        CARD_ID,
        kind="human",
        actor="You",
        text="| part | note |\n| --- | --- |\n| `a.py` | <b>raw</b> |\n\n```html\n<script>timeline()</script>\n```\n\n[docs](https://example.com/timeline)",
        trust=TrustLevel.HIGH,
    )

@given("a card with a long Markdown brief")
def long_brief(review: ReviewCtx) -> None:
    card = review.store.get_card(CARD_ID)
    assert card is not None
    card.description = "# Long brief\n\n" + ("A readable paragraph.\n\n" * 20)
    review.store._conn.execute("UPDATE cards SET description = ? WHERE id = ?", (card.description, CARD_ID))
    review.store._conn.commit()

@then("the description has safe rendered Markdown")
def description_rendered(review: ReviewCtx) -> None:
    card = next(c for c in review.state["cards"] if c["id"] == CARD_ID)
    assert "<h1>Brief" in card["description_html"]
    assert '<strong>bold</strong>' in card["description_html"]
    assert '<a href="https://example.com/doc"' in card["description_html"]

@then("the timeline entry has a table, code block and safe link")
def timeline_rendered(review: ReviewCtx) -> None:
    card = next(c for c in review.state["cards"] if c["id"] == CARD_ID)
    entry = next(e for e in card["timeline"] if e["actor"] == "You")
    assert "<table>" in entry["text_html"]
    assert '<pre><code class="lang-html">' in entry["text_html"]
    assert '<a href="https://example.com/timeline"' in entry["text_html"]

@then("no description or timeline HTML contains scripts or event handlers")
def markdown_html_inert(review: ReviewCtx) -> None:
    card = next(c for c in review.state["cards"] if c["id"] == CARD_ID)
    values = [card["description_html"], *(e["text_html"] for e in card["timeline"])]
    combined = "\n".join(values)
    assert "<script" not in combined
    assert "<img" not in combined
    assert "<b>" not in combined
    assert "onerror=" not in combined

@then("the state marks the brief as collapseable")
def brief_is_collapseable(review: ReviewCtx) -> None:
    card = next(c for c in review.state["cards"] if c["id"] == CARD_ID)
    assert card["description_long"] is True

@when(parsers.parse('the next attempt of that card fails with exit code {code:d} and stderr "{stderr}"'))
def attempt_fails(review: ReviewCtx, code: int, stderr: str) -> None:
    review.store.record_attempt_failure(CARD_ID, exit_code=code, stderr_tail=stderr)


@then("the rendered report has a heading, a list, a table, a code block and a safe link")
def rendered_structure(review: ReviewCtx) -> None:
    html = review.report["html"]
    for fragment in ("<h1>", "<ul><li><strong>bold</strong> item</li>", "<table>", "<td><code>a.py</code></td>", '<pre><code class="lang-html">'):
        assert fragment in html
    assert '<a href="https://example.com/a_b?x=1&amp;y=2" target="_blank" rel="noopener noreferrer">docs</a>' in html


@then("the rendered report contains no script element, event handler or script URL")
def rendered_is_inert(review: ReviewCtx) -> None:
    tags = re.findall(r"<[^>]*>", review.report["html"])
    assert not [t for t in tags if re.match(r"<(script|img|b)\b", t)]
    assert not [t for t in tags if re.search(r"""\son\w+=|href="(?!https?:|mailto:)""", t)]


@then("the raw report text is returned unchanged")
def raw_unchanged(review: ReviewCtx) -> None:
    assert review.report["content"] == HOSTILE_REPORT


@then(parsers.re(r'the result summary is "(?P<summary>.*)"'))
def result_summary(review: ReviewCtx, summary: str) -> None:
    result = review.result()
    assert result is not None
    assert result["summary"] == summary


@then(parsers.parse('the result shows a failure with exit code {code:d} and summary "{summary}"'))
def result_failure(review: ReviewCtx, code: int, summary: str) -> None:
    result = review.result()
    assert result is not None
    assert (result["failed"], result["exit_code"], result["summary"]) == (True, code, summary)


@then("the result shows no commit or test command")
def result_without_gates(review: ReviewCtx) -> None:
    result = review.result()
    assert result is not None
    assert (result["commit_sha"], result["test_cmd"]) == ("", "")


@then("the card has no result")
def no_result(review: ReviewCtx) -> None:
    assert review.result() is None


def _report(review: ReviewCtx, text: str) -> None:
    path = review.tmp_path / "report.md"
    path.write_text(text, encoding="utf-8")
    _ready_for_review(review, "done", str(path))


@given("a card whose worker report has mermaid, python and unlabeled fences")
def fenced_report(review: ReviewCtx) -> None:
    _report(
        review,
        "```mermaid\nflowchart LR\n  A[<img src=x>] --> B\n```\n\n"
        "```python title\nprint(1)\n```\n\n```\nplain\n```\n\n"
        '```a"onclick="x\ny\n```\n',
    )


@then("the mermaid fence is a diagram block holding its escaped source")
def mermaid_block(review: ReviewCtx) -> None:
    expected = '<div class="mermaid-block" data-mermaid>flowchart LR\n  A[&lt;img src=x&gt;] --&gt; B</div>'
    assert expected in review.report["html"]


@then("the other fences are code blocks labelled with their language")
def labelled_code_blocks(review: ReviewCtx) -> None:
    html = review.report["html"]
    assert '<pre><code class="lang-python">print(1)</code></pre>' in html
    assert "<pre><code>plain</code></pre>" in html
    assert '<pre><code class="lang-a&quot;onclick=&quot;x">y</code></pre>' in html


HOSTILE_SVG = """```svg
<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 10 10" onload="alert(1)">
  <script>alert(2)</script>
  <style>*{display:none}</style>
  <foreignObject><body xmlns="http://www.w3.org/1999/xhtml"><img src="x" onerror="alert(3)"/></body></foreignObject>
  <a href="javascript:alert(4)"><text>link</text></a>
  <defs>
    <linearGradient id="toast"><stop offset="0" stop-color="red"/></linearGradient>
    <linearGradient id="g2" xlink:href="#toast"/>
    <linearGradient id="g3" href="https://evil.example/g.svg#x"/>
    <marker id="arrow" markerWidth="4"><path d="M0 0L4 2"/></marker>
  </defs>
  <rect width="5" height="5" fill="url(#toast)" onclick="alert(5)" style="fill:red" class="toast"/>
  <rect fill="url(https://evil.example/p.svg#x)" stroke="u\\72l(https://evil.example/q)"/>
  <path d="M0 0" marker-end="url('#arrow')" filter="url(#f)"/>
  <text x="1" y="2">a &lt;script&gt; b<tspan>c</tspan>d</text>
</svg>
```
"""


@given("a card whose worker report has a hostile SVG fence")
def hostile_svg(review: ReviewCtx) -> None:
    _report(review, HOSTILE_SVG)


def _svg_id(html: str, name: str) -> str:
    found = re.search(rf'id="(svg-[0-9a-f]+-{name})"', html)
    assert found, name
    return found[1]


@then("the SVG drawing survives with its internal references intact")
def svg_survives(review: ReviewCtx) -> None:
    html = review.report["html"]
    gradient, arrow = _svg_id(html, "toast"), _svg_id(html, "arrow")
    for fragment in (
        'viewBox="0 0 10 10"',
        "<linearGradient ",
        '<marker id=',
        'markerWidth="4"',
        f'fill="url(#{gradient})"',
        f'marker-end="url(#{arrow})"',
        f'href="#{gradient}"',
        '<text x="1" y="2">a &lt;script&gt; b<tspan>c</tspan>d</text>',
    ):
        assert fragment in html


@then("the SVG carries no script, event handler, foreign content or external reference")
def svg_inert(review: ReviewCtx) -> None:
    html = review.report["html"]
    tags = " ".join(re.findall(r"<[^>]*>", html))
    assert not re.search(r"<(script|style|foreignObject|body|img|a)\b", tags)
    assert not re.search(r"\son\w+=|\sstyle=|\sclass=\"toast|\sfilter=", tags)
    for needle in ("javascript:", "evil.example", "alert", "display:none"):
        assert needle not in html


@then("the SVG ids cannot collide with dashboard element ids")
def svg_ids_scoped(review: ReviewCtx) -> None:
    assert 'id="toast"' not in review.report["html"]


BROKEN_SVG = {
    "not well formed": "<svg><rect></svg>",
    "declaring an entity": '<!DOCTYPE svg [<!ENTITY a "aaaa">]><svg><text>&a;</text></svg>',
    "not rooted at svg": "<html><script>alert(1)</script></html>",
}


@given(parsers.parse("a card whose worker report has an SVG fence that is {defect}"))
def broken_svg(review: ReviewCtx, defect: str) -> None:
    _report(review, f"```svg\n{BROKEN_SVG[defect]}\n```\n")


@then("the report shows the SVG source as inert code")
def svg_as_source(review: ReviewCtx) -> None:
    html = review.report["html"]
    assert html.startswith('<pre><code class="lang-svg">&lt;')
    assert re.findall(r"<[^>]*>", html) == ["<pre>", '<code class="lang-svg">', "</code>", "</pre>"]


CALLOUT_KINDS = ("note", "tip", "important", "warning", "caution")


@given("a card whose worker report has a blockquote and every callout kind")
def callout_report(review: ReviewCtx) -> None:
    callouts = "\n\n".join(f"> [!{kind.upper()}]\n> **{kind}** body\n>\n> - item" for kind in CALLOUT_KINDS)
    _report(review, f"intro\n> quoted <b>x</b>\n> > nested\n\n{callouts}\n")


@then("each callout is rendered with its kind and body")
def callouts_rendered(review: ReviewCtx) -> None:
    html = review.report["html"]
    for kind in CALLOUT_KINDS:
        assert (
            f'<div class="callout callout-{kind}"><div class="callout-title">{kind.title()}</div>'
            f"<p><strong>{kind}</strong> body</p>\n<ul><li>item</li></ul></div>"
        ) in html
    assert "[!" not in html


@then("the plain blockquote stays a blockquote")
def quote_rendered(review: ReviewCtx) -> None:
    expected = (
        "<p>intro</p>\n<blockquote><p>quoted &lt;b&gt;x&lt;/b&gt;</p>\n"
        "<blockquote><p>nested</p></blockquote></blockquote>"
    )
    assert expected in review.report["html"]


@given("a card whose worker report nests quotes thousands of levels deep")
def deep_quotes(review: ReviewCtx) -> None:
    _report(review, ">" * 5000 + " bottom\n")


@then("the report is rendered")
def report_rendered(review: ReviewCtx) -> None:
    assert "bottom" in review.report["html"]


def _ready_with_diff(review: ReviewCtx, diff_stat: str) -> None:
    review.store.mark_needs_review(
        card_id=CARD_ID, commit_sha="abc1234", test_cmd="pytest", summary="done", diff_stat=diff_stat
    )


@given("a card ready for review with a git diff stat")
def git_diff(review: ReviewCtx) -> None:
    # The leading space of the first line is stripped by the adapters.
    _ready_with_diff(
        review,
        "src/a.py                 | 12 +++++++++---\n"
        " big.txt                 | 500 ++++++++------\n"
        " logo.png                | Bin 0 -> 100 bytes\n"
        " old name => new name    |   0\n"
        " 4 files changed, 295 insertions(+), 217 deletions(-)",
    )


@then("the result lists the git changes per file with totals")
def git_diff_parsed(review: ReviewCtx) -> None:
    result = review.result()
    assert result is not None
    assert result["diff_files"] == [
        {"path": "src/a.py", "add": 9, "del": 3},
        # git scales long graphs, so per-file counts are apportioned from the graph.
        {"path": "big.txt", "add": 286, "del": 214},
        {"path": "logo.png", "add": 0, "del": 0},
        {"path": "old name => new name", "add": 0, "del": 0},
    ]
    assert (result["files_changed"], result["total_add"], result["total_del"]) == (4, 295, 217)


@given("a card ready for review with an ovnfs diff stat")
def ovnfs_diff(review: ReviewCtx) -> None:
    _ready_with_diff(review, "2 paths changed, +8 -3\nM\tsrc/a b.py\t+8 -1\nD\told.txt\t+0 -2")


@then("the result lists the ovnfs changes per file with totals")
def ovnfs_diff_parsed(review: ReviewCtx) -> None:
    result = review.result()
    assert result is not None
    assert result["diff_files"] == [{"path": "src/a b.py", "add": 8, "del": 1}, {"path": "old.txt", "add": 0, "del": 2}]
    assert (result["files_changed"], result["total_add"], result["total_del"]) == (2, 8, 3)


@when("the dashboard page and its diagram library are requested")
def request_page_and_library(review: ReviewCtx) -> None:
    review.responses = [review.raw_get("/"), review.raw_get("/static/mermaid.min.js")]


@then("the page restricts content to the local server")
def page_policy(review: ReviewCtx) -> None:
    policy = review.responses[0][2]["Content-Security-Policy"]
    assert "default-src 'none'" in policy
    assert "connect-src 'self'" in policy
    assert "http" not in policy and "*" not in policy


@then("the library is served as cacheable JavaScript")
def library_served(review: ReviewCtx) -> None:
    _, status, headers, body = review.responses[1]
    assert status == 200
    assert headers["Content-Type"].startswith("text/javascript")
    assert headers["Cache-Control"] == "public, max-age=86400, immutable"
    assert b"mermaid" in body


@when("the dashboard posts a deep review action")
def post_deep_review(review: ReviewCtx) -> None:
    review.state = review.post("/api/action", {"kind": "deep_review", "card_id": CARD_ID})


@when("the dashboard posts a 2nd model debate action")
def post_debate_review(review: ReviewCtx) -> None:
    # Pin one model: the host hugin.toml may configure a second one.
    review.server.settings.review = ReviewSettings()
    with pytest.raises(urllib.error.HTTPError) as refused:
        review.post("/api/action", {"kind": "debate_review", "card_id": CARD_ID})
    review.state = json.loads(refused.value.read())


@then(parsers.parse('the action is refused because of "{reason}"'))
def action_refused(review: ReviewCtx, reason: str) -> None:
    assert reason in review.state["message"]


@then("the state contains a DEEP child with the deep review preset and prompt")
def deep_review_child(review: ReviewCtx) -> None:
    child_id = review.state["child_card_id"]
    state = review.get("/api/state")
    child = next(card for card in state["cards"] if card["id"] == child_id)
    assert child["parent_id"] == CARD_ID
    assert child["review_of"] == CARD_ID
    assert child["priority"] == "DEEP"
    assert child["model_override"] == "github-copilot/gpt-6.2-sol-1m"
    assert child["inject_prompt"] == "prompts/review.md"
    assert child["isolation"] == "ephemeral"
    assert child["origin"] == "user_direct"


@when("files outside the static allowlist are requested")
def request_outside_allowlist(review: ReviewCtx) -> None:
    review.responses = [
        review.raw_get(path)
        for path in (
            "/static/",
            "/static/mermaid.LICENSE",
            "/static/../server.py",
            "/static/%2e%2e/server.py",
            "/static/..%2fserver.py",
            "/static//etc/passwd",
            "/static/./mermaid.min.js",
            "/static/sub/mermaid.min.js",
        )
    ]


@then("every such request is not found")
def all_not_found(review: ReviewCtx) -> None:
    assert [(path, status) for path, status, _, _ in review.responses if status != 404] == []


@when("the review prompt files are loaded")
def load_review_prompts(review: ReviewCtx) -> None:
    root = Path(__file__).resolve().parents[2]
    review.review_prompts = {
        "code-review": (root / "config/defaults/prompts/review.md").read_text(encoding="utf-8"),
        "pr-review-guide": (root / "config/defaults/prompts/review-guide.md").read_text(encoding="utf-8"),
    }


@then("review.md is the code-review playbook")
def code_review_prompt(review: ReviewCtx) -> None:
    prompt = review.review_prompts["code-review"]
    assert "Three-Pass Review" in prompt
    assert "Actionable Finding Admission" in prompt
    assert "## Actionable findings" in prompt


@then("review-guide.md is the pr-review-guide playbook")
def pr_review_guide_prompt(review: ReviewCtx) -> None:
    prompt = review.review_prompts["pr-review-guide"]
    assert "Visual-First PR Review Guide" in prompt
    assert "## Visual Review Map" in prompt
    assert "Mermaid first" in prompt
