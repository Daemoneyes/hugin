"""Minimal JSON-RPC 2.0 MCP stdio server exposing Hugin's role-scoped atomic tools."""

from __future__ import annotations

import json
import os
import sys
from typing import Any, TextIO

from hugin.adapters import build_attempt_handoff
from hugin.config import load_presets, load_prompt_text
from hugin.models import (
    CARD_ID_ENV,
    DEFAULT_PLAYBOOK,
    ISOLATION_ALIASES,
    ISOLATION_MODES,
    CardStatus,
    Priority,
    TrustLevel,
    is_playbook_path,
)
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
        "description": (
            "Create a new ticket card (optional 1-level parent_id and fan-in depends_on_ids). "
            "When invoked by a worker (HUGIN_CARD_ID set), parent_id is forced to the worker card, "
            "origin becomes agent_derived/medium, and only isolated ephemeral children may auto_start. "
            "NEVER use it to ask for human approval; use card_request_decision for that."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "title": {"type": "string"},
                "description": {"type": "string", "description": "Task instructions for the worker."},
                "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3", "DEEP"]},
                "lane": {"type": "string"},
                "project_id": {"type": "string", "description": "Stable project identifier for project-scoped card sequences."},
                "project_prefix": {"type": "string", "description": "Uppercase card ID prefix, such as ALP."},
                "project": {"type": "string", "description": "Alias for project_id."},
                "prefix": {"type": "string", "description": "Alias for project_prefix."},
                "parent_id": {"type": "string"},
                "depends_on_id": {"type": "string"},
                "depends_on_ids": {"type": "array", "items": {"type": "string"}},
                "origin": {"type": "string"},
                "preset": {"type": "string", "description": "A preset name from presets.toml."},
                "inject_prompt": {
                    "type": "string",
                    "description": "Playbook file such as prompts/implement.md. Task text goes in description.",
                },
                "isolation": {"type": "string", "enum": [*ISOLATION_MODES, *ISOLATION_ALIASES]},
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
        "description": (
            "Submit deterministic test/commit evidence with optional structured decisions. "
            "Mergeable cards with unmerged checkouts, ephemeral research cards, and decisions flagged "
            "needs_human_ack stay in needs_review until human review or merge."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string"},
                "commit_sha": {"type": "string"},
                "test_cmd": {"type": "string"},
                "exit_code": {"type": "integer"},
                "summary": {"type": "string"},
                "diff_stat": {"type": "string"},
                "decisions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "category": {
                                "type": "string",
                                "enum": [
                                    "reuse_vs_new",
                                    "contract_change",
                                    "behavior_boundary",
                                    "scope_cut",
                                    "assumption",
                                ],
                            },
                            "choice": {"type": "string"},
                            "alternatives": {"type": "string"},
                            "reason": {"type": "string"},
                            "risk": {"type": "string"},
                            "needs_human_ack": {"type": "boolean"},
                        },
                        "required": ["category", "choice", "alternatives", "reason", "risk", "needs_human_ack"],
                    },
                },
            },
            "required": ["card_id", "commit_sha", "test_cmd", "exit_code", "summary"],
        },
    },
    {
        "name": "card_request_decision",
        "description": (
            "Ask the human a concise decision question, attached to YOUR OWN card_id, which pauses the card. "
            "Do NOT call board_create_card first to make a separate approval card. "
            "End your turn after calling; you are resumed with the answer."
        ),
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


def _card_config(args: dict[str, Any]) -> tuple[str, str, str]:
    """Validate and normalize the preset, playbook, and isolation of a new card."""
    preset = str(args.get("preset", "standard"))
    presets = load_presets()
    if preset not in presets:
        raise ValueError(f"unknown preset {preset!r}; expected one of {', '.join(presets)}")
    playbook = str(args.get("inject_prompt", DEFAULT_PLAYBOOK))
    if not (is_playbook_path(playbook) and load_prompt_text(playbook)):
        raise ValueError(
            f"inject_prompt must name an existing playbook such as {DEFAULT_PLAYBOOK}; "
            "put task instructions in description"
        )
    requested = str(args.get("isolation", "ovnfs_mergeable"))
    isolation = ISOLATION_ALIASES.get(requested, requested)
    if isolation not in ISOLATION_MODES:
        raise ValueError(f"unknown isolation {requested!r}; expected one of {', '.join(ISOLATION_MODES)}")
    return preset, playbook, isolation


def _handle_tool_call(store: BoardStore, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "board_list":
        cards = [c.to_dict() for c in store.list_cards(include_archived=bool(args.get("include_archived", False)))]
        return {"cards": cards}
    if name == "board_create_card":
        schema = next(t["inputSchema"] for t in TOOLS if t["name"] == name)
        unknown = args.keys() - schema["properties"].keys()
        if unknown:
            raise ValueError(f"unknown arguments: {', '.join(sorted(unknown))}")
        preset, playbook, isolation = _card_config(args)
        own_card_id = os.environ.get(CARD_ID_ENV)
        if own_card_id:
            requested_parent = args.get("parent_id")
            if requested_parent is not None and str(requested_parent) != own_card_id:
                raise ValueError(
                    f"worker on {own_card_id} must attach children to {own_card_id}, not {requested_parent}"
                )
            parent_id: str | None = own_card_id
            origin = "agent_derived"
            trust = TrustLevel.MEDIUM
            # Only read-only ephemeral children may auto-start when spawned by a worker.
            auto_start = bool(args.get("auto_start", False)) and isolation == "ovnfs_ephemeral"
        else:
            parent_id = args.get("parent_id")
            origin = str(args.get("origin", "user_direct"))
            trust = TrustLevel.HIGH if origin == "user_direct" else TrustLevel.LOW
            auto_start = bool(args.get("auto_start", False)) and trust == TrustLevel.HIGH
        card = store.create_card(
            title=str(args["title"]),
            description=str(args.get("description", "")),
            priority=Priority(str(args.get("priority", "P1"))),
            lane=str(args.get("lane", "standard")),
            status=CardStatus.AWAITING_APPROVAL,
            project_id=args.get("project_id") or args.get("project"),
            project=args.get("project"),
            project_prefix=args.get("project_prefix") or args.get("prefix"),
            prefix=args.get("prefix"),
            parent_id=parent_id,
            depends_on_id=args.get("depends_on_id"),
            depends_on_ids=args.get("depends_on_ids"),
            auto_start=auto_start,
            origin=origin,
            trust=trust,
            preset=preset,
            inject_prompt=playbook,
            isolation=isolation,
        )
        return {"card": card.to_dict()}
    if name == "board_get_card":
        cid = str(args["card_id"])
        found = store.get_card(cid)
        if found is None:
            raise ValueError(f"card {cid} not found")
        return {"card": found.to_dict(timeline=store.list_timeline(cid), overlap=store.get_overlap_for_card(cid))}
    if name == "board_respawn":
        own_card_id = os.environ.get(CARD_ID_ENV)
        if own_card_id:
            raise ValueError(f"board_respawn is forbidden inside worker context ({own_card_id})")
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
        own_card_id = os.environ.get(CARD_ID_ENV)
        requested_trust = TrustLevel(str(args.get("trust", "medium")))
        trust = TrustLevel.MEDIUM if own_card_id and requested_trust == TrustLevel.HIGH else requested_trust
        entry = store.append_timeline(
            str(args["card_id"]),
            kind="ai",
            actor=str(args.get("actor", "Worker")),
            text=str(args["text"]),
            trust=trust,
        )
        return {"entry": entry.to_dict()}
    if name == "card_submit_evidence":
        cid = str(args["card_id"])
        own_card_id = os.environ.get(CARD_ID_ENV)
        if own_card_id and cid != own_card_id:
            raise ValueError(f"card_submit_evidence is limited to your own card {own_card_id}, not {cid}")
        card = store.submit_evidence(
            card_id=cid,
            commit_sha=str(args["commit_sha"]),
            test_cmd=str(args["test_cmd"]),
            exit_code=int(args["exit_code"]),
            summary=str(args["summary"]),
            diff_stat=str(args.get("diff_stat", "")),
            decisions=args.get("decisions"),
        )
        return {"card": card.to_dict()}
    if name == "card_request_decision":
        cid = str(args["card_id"])
        own = os.environ.get(CARD_ID_ENV)
        if own and cid != own:
            raise ValueError(f"card_request_decision is limited to your own card {own}, not {cid}")
        card = store.request_feedback(cid, str(args["question"]))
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
