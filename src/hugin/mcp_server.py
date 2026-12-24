"""Minimal JSON-RPC 2.0 MCP stdio server exposing Hugin's role-scoped atomic tools."""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from hugin.adapters import build_attempt_handoff
from hugin.models import CardStatus, Priority, TrustLevel
from hugin.store import BoardStore

TOOLS: list[dict[str, Any]] = [
    {
        "name": "board_list",
        "description": "List active Hugin board cards.",
        "inputSchema": {
            "type": "object",
            "properties": {"include_archived": {"type": "boolean"}},
        },
    },
    {
        "name": "board_create_card",
        "description": "Create a new ticket card (optional 1-level parent_id and single depends_on_id).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3", "DEEP"]},
                "lane": {"type": "string"},
                "parent_id": {"type": "string"},
                "depends_on_id": {"type": "string"},
                "origin": {"type": "string"},
                "preset": {"type": "string"},
                "inject_prompt": {"type": "string"},
                "isolation": {"type": "string"},
                "auto_start": {"type": "boolean"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "board_get_card",
        "description": "Get full card state, timeline, and active overlap info.",
        "inputSchema": {
            "type": "object",
            "properties": {"card_id": {"type": "string"}},
            "required": ["card_id"],
        },
    },
    {
        "name": "board_respawn",
        "description": "Respawn a worker with an automatic Attempt Handoff Brief (preserves ovnfs by default).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string"},
                "new_preset": {"type": "string"},
                "reset_ovnfs": {"type": "boolean"},
                "note": {"type": "string"},
            },
            "required": ["card_id"],
        },
    },
    {
        "name": "card_append_note",
        "description": "Append a milestone or comment to a card's timeline.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string"},
                "actor": {"type": "string"},
                "text": {"type": "string"},
                "trust": {"type": "string", "enum": ["high", "medium", "low"]},
            },
            "required": ["card_id", "text"],
        },
    },
    {
        "name": "card_submit_evidence",
        "description": "Submit deterministic test/commit evidence (exit_code=0 transitions card to done).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string"},
                "commit_sha": {"type": "string"},
                "test_cmd": {"type": "string"},
                "exit_code": {"type": "integer"},
                "summary": {"type": "string"},
                "diff_stat": {"type": "string"},
            },
            "required": ["card_id", "commit_sha", "test_cmd", "exit_code", "summary"],
        },
    },
    {
        "name": "card_request_decision",
        "description": "Pause and ask the human a concise decision question on the card.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string"},
                "question": {"type": "string"},
            },
            "required": ["card_id", "question"],
        },
    },
    {
        "name": "card_flag_conflict",
        "description": "Declare active_paths for a running card and detect zero-A2A overlaps.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string"},
                "paths": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["card_id", "paths"],
        },
    },
]


def _handle_tool_call(store: BoardStore, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "board_list":
        cards = [c.to_dict() for c in store.list_cards(include_archived=bool(args.get("include_archived", False)))]
        return {"cards": cards}
    if name == "board_create_card":
        origin = str(args.get("origin", "user_direct"))
        trust = TrustLevel.HIGH if origin == "user_direct" else TrustLevel.LOW
        auto_start = bool(args.get("auto_start", False)) and trust == TrustLevel.HIGH
        status = CardStatus.RUNNING if auto_start else CardStatus.AWAITING_APPROVAL
        card = store.create_card(
            title=str(args["title"]),
            priority=Priority(str(args.get("priority", "P1"))),
            lane=str(args.get("lane", "standard")),
            status=status,
            parent_id=args.get("parent_id"),
            depends_on_id=args.get("depends_on_id"),
            origin=origin,
            trust=trust,
            preset=str(args.get("preset", "standard")),
            inject_prompt=str(args.get("inject_prompt", "prompts/implement.md")),
            isolation=str(args.get("isolation", "ovnfs_mergeable")),
        )
        return {"card": card.to_dict()}
    if name == "board_get_card":
        cid = str(args["card_id"])
        found = store.get_card(cid)
        if found is None:
            raise ValueError(f"card {cid} not found")
        return {"card": found.to_dict(timeline=store.list_timeline(cid), overlap=store.get_overlap_for_card(cid))}
    if name == "board_respawn":
        cid = str(args["card_id"])
        handoff = build_attempt_handoff(
            store,
            card_id=cid,
            new_preset=args.get("new_preset"),
            reset_ovnfs=bool(args.get("reset_ovnfs", False)),
            human_note=str(args.get("note", "")),
        )
        card = store.respawn_card(
            card_id=cid,
            new_preset=args.get("new_preset"),
            reset_ovnfs=bool(args.get("reset_ovnfs", False)),
            handoff=handoff,
        )
        return {"card": card.to_dict(), "handoff_prompt": handoff.render_prompt()}
    if name == "card_append_note":
        entry = store.append_timeline(
            str(args["card_id"]),
            kind="ai",
            actor=str(args.get("actor", "Worker")),
            text=str(args["text"]),
            trust=TrustLevel(str(args.get("trust", "medium"))),
        )
        return {"entry": entry.to_dict()}
    if name == "card_submit_evidence":
        card = store.submit_evidence(
            card_id=str(args["card_id"]),
            commit_sha=str(args["commit_sha"]),
            test_cmd=str(args["test_cmd"]),
            exit_code=int(args["exit_code"]),
            summary=str(args["summary"]),
            diff_stat=str(args.get("diff_stat", "")),
        )
        return {"card": card.to_dict()}
    if name == "card_request_decision":
        card = store.request_feedback(str(args["card_id"]), str(args["question"]))
        return {"card": card.to_dict()}
    if name == "card_flag_conflict":
        overlaps = store.declare_active_paths(str(args["card_id"]), [str(p) for p in args["paths"]])
        return {"overlaps": overlaps}
    raise ValueError(f"unknown tool: {name}")


def serve_mcp_stdio(store: BoardStore, *, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
    inp = stdin or sys.stdin
    out = stdout or sys.stdout
    for raw_line in inp:
        line = raw_line.strip()
        if not line:
            continue
        req = json.loads(line)
        req_id = req.get("id")
        method = req.get("method", "")
        params = req.get("params") or {}
        if req_id is None:
            continue  # notification
        try:
            if method == "initialize":
                result: dict[str, Any] = {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "hugin", "version": "0.1.0"},
                }
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                payload = _handle_tool_call(store, str(params["name"]), dict(params.get("arguments") or {}))
                result = {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}
            else:
                raise ValueError(f"unsupported method: {method}")
            resp = {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}
        out.write(json.dumps(resp, ensure_ascii=False) + "\n")
        out.flush()
