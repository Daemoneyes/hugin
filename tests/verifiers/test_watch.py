"""Unit tests for the hugin watch SSE event waiter."""

from __future__ import annotations

import io
import json
import threading
import time
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from hugin import cli


class WatchHTTPServer(ThreadingHTTPServer):
    watch_cards: list[dict[str, Any]]
    watch_change: str | None
    watch_hold_seconds: float


class WatchHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def do_GET(self) -> None:
        server = self.server
        assert isinstance(server, WatchHTTPServer)
        if self.path == "/api/state":
            payload = json.dumps({"cards": server.watch_cards}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if self.path in ("/api/events", "/events"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            if server.watch_change is not None:
                server.watch_cards = [dict(card, status=server.watch_change) for card in server.watch_cards]
                server.watch_change = None
                self.wfile.write(b"event: state\ndata: {\"toast\":\"changed\"}\n\n")
                self.wfile.flush()
            else:
                time.sleep(server.watch_hold_seconds)
            return
        self.send_response(404)
        self.end_headers()


def start_watch_server(cards: list[dict[str, Any]], *, change: str | None = None, hold: float = 0.0) -> tuple[WatchHTTPServer, str]:
    server = WatchHTTPServer(("127.0.0.1", 0), WatchHandler)
    server.watch_cards = cards
    server.watch_change = change
    server.watch_hold_seconds = hold
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = int(server.server_address[1])
    return server, f"http://127.0.0.1:{port}"


def test_transition_detection_ignores_preexisting_done_card() -> None:
    previous = {"HUG-300": {"id": "HUG-300", "status": "done", "title": "Done"}}
    current = {"HUG-300": {"id": "HUG-300", "status": "done", "title": "Done"}}

    assert cli.detect_card_transitions(previous, current, {"done"}, set()) == []


def test_card_and_states_filters() -> None:
    previous = {
        "HUG-301": {"id": "HUG-301", "status": "running", "title": "One"},
        "HUG-302": {"id": "HUG-302", "status": "running", "title": "Two"},
    }
    current = {
        "HUG-301": {"id": "HUG-301", "status": "needs_review", "title": "One"},
        "HUG-302": {"id": "HUG-302", "status": "blocked", "title": "Two"},
    }

    emitted = cli.detect_card_transitions(previous, current, {"needs_review"}, {"HUG-301"})
    assert [event["card_id"] for event in emitted] == ["HUG-301"]
    assert cli.detect_card_transitions(previous, current, {"failed"}, set()) == []


def test_once_json_output_and_exit_zero() -> None:
    server, base = start_watch_server(
        [{"id": "HUG-303", "title": "Review me", "status": "running", "kind": "FEAT", "status_changed_at": 100.0}],
        change="needs_review",
    )
    output = io.StringIO()
    try:
        with redirect_stdout(output):
            exit_code = cli.main(["watch", "--url", base, "--once", "--timeout", "2", "--json"])
    finally:
        server.shutdown()
        server.server_close()

    assert exit_code == 0
    lines = [line for line in output.getvalue().splitlines() if line]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert set(payload) == {"card_id", "from_status", "to_status", "title", "kind", "pr_url", "summary", "ts"}
    assert payload["card_id"] == "HUG-303"
    assert payload["from_status"] == "running"
    assert payload["to_status"] == "needs_review"


def test_timeout_exit_eight() -> None:
    server, base = start_watch_server(
        [{"id": "HUG-304", "title": "Waiting", "status": "running", "kind": "FEAT"}],
        hold=0.5,
    )
    try:
        exit_code = cli.main(["watch", "--url", base, "--timeout", "0.05"])
    finally:
        server.shutdown()
        server.server_close()

    assert exit_code == 8
