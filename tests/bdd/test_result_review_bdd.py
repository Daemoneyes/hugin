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
    store.create_card(card_id=CARD_ID, title="Review me")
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
