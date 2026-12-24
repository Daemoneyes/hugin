"""End-to-end tests: real HTTP+SSE server + real MCP stdio JSON-RPC + SQLite WAL."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path
from typing import Any

from hugin.models import CardStatus, Priority
from hugin.server import HuginHTTPServer
from hugin.store import BoardStore, SimulatedClock


def _http_json(url: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    if payload is None:
        with urllib.request.urlopen(url, timeout=5) as resp:
            data: dict[str, Any] = json.loads(resp.read().decode("utf-8"))
            return data
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        data2: dict[str, Any] = json.loads(resp.read().decode("utf-8"))
        return data2


def test_e2e_http_dashboard_approve_override_respawn_and_force_done(tmp_path: Path) -> None:
    db_path = tmp_path / "hugin.sqlite"
    store = BoardStore(db_path, clock=SimulatedClock())
    store.create_card(
        card_id="HUG-104",
        title="Prod 5xx triage",
        priority=Priority.P0,
        status=CardStatus.AWAITING_APPROVAL,
        preset="standard",
        recommended_preset="standard",
        inject_prompt="prompts/rca.md",
        recommended_prompt="prompts/rca.md",
        isolation="ovnfs_ephemeral",
        recommended_isolation="ovnfs_ephemeral",
    )

    server = HuginHTTPServer(("127.0.0.1", 0), store=store)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert "Hugin" in html
            assert "updateAttentionProtocol" in html

        # Approve with preset override + inline comment
        res = _http_json(
            f"{base}/api/approve",
            {
                "card_id": "HUG-104",
                "preset": "deep",
                "inject_prompt": "prompts/rca.md",
                "isolation": "ovnfs_ephemeral",
                "comment": "Focus on envoy 503 first",
            },
        )
        assert res["ok"] is True

        state = _http_json(f"{base}/api/state")
        card = next(c for c in state["cards"] if c["id"] == "HUG-104")
        assert card["status"] == "running"
        assert card["preset"] == "deep"
        assert len(state["overrides"]) == 1

        # Respawn preserving ovnfs by default + preset upgrade
        res_r = _http_json(
            f"{base}/api/action",
            {"kind": "respawn", "card_id": "HUG-104", "preset": "agy-fusion", "reset_ovnfs": False, "note": "Check pool"},
        )
        assert res_r["ok"] is True

        # Human Force Done
        res_d = _http_json(f"{base}/api/action", {"kind": "force_done", "card_id": "HUG-104"})
        assert res_d["ok"] is True
        state2 = _http_json(f"{base}/api/state")
        card2 = next(c for c in state2["cards"] if c["id"] == "HUG-104")
        assert card2["status"] == "done"
    finally:
        server.shutdown()
        server.server_close()


def test_e2e_mcp_stdio_roundtrip(tmp_path: Path) -> None:
    db_path = tmp_path / "mcp.sqlite"
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "board_create_card",
                "arguments": {"title": "MCP created bugfix", "priority": "P1", "origin": "user_direct"},
            },
        },
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "board_list", "arguments": {}}},
    ]
    stdin_payload = "\n".join(json.dumps(r) for r in requests) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "hugin.cli", "mcp", "--db", str(db_path)],
        input=stdin_payload,
        text=True,
        capture_output=True,
        timeout=15,
        check=True,
    )
    lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
    assert len(lines) == 4
    tool_names = {t["name"] for t in lines[1]["result"]["tools"]}
    assert {"board_list", "board_create_card", "card_submit_evidence", "card_append_note"}.issubset(tool_names)
    created = json.loads(lines[2]["result"]["content"][0]["text"])
    assert created["card"]["title"] == "MCP created bugfix"
    listed = json.loads(lines[3]["result"]["content"][0]["text"])
    assert len(listed["cards"]) == 1
