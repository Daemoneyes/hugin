"""BDD step definitions for the dashboard Result / Review card."""

from __future__ import annotations

import json
import re
import threading
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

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

    def get(self, path: str) -> dict[str, Any]:
        url = f"http://127.0.0.1:{self.server.server_address[1]}{path}"
        with urllib.request.urlopen(url) as resp:
            out: dict[str, Any] = json.loads(resp.read())
            return out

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
    assert "<pre><code>" in entry["text_html"]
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
    for fragment in ("<h1>", "<ul><li><strong>bold</strong> item</li>", "<table>", "<td><code>a.py</code></td>", "<pre><code>"):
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
