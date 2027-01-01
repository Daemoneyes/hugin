"""Minimal JSON-RPC 2.0 MCP stdio server exposing Hugin's 7 role-scoped atomic tools."""

from __future__ import annotations

import json
import os
import sys
from typing import Any, TextIO

from hugin.adapters import build_handoff_brief
from hugin.card_types import card_type_for
from hugin.config import load_presets, load_prompt_text, load_settings
from hugin.decision import check_trust_redline
from hugin.models import (
    CARD_ID_ENV,
    DEFAULT_PLAYBOOK,
    ISOLATION_MODES,
    LEGACY_ISOLATION_MAP,
    TAKEOVER_ENV,
    CardStatus,
    Priority,
    TrustLevel,
    is_playbook_path,
    normalize_isolation,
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
            "In a human Take Over session (HUGIN_TAKEOVER=1), an omitted parent_id defaults to the taken-over "
            "card and origin/trust/auto_start follow the user_direct rules. "
            "In both, the number of children per card is capped (max_children_per_parent). "
            "NEVER use it to ask for human approval; use card_request_decision for that."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "title": {"type": "string"},
                "description": {"type": "string", "description": "Task instructions for the worker."},
                "priority": {"type": "string", "enum": ["P0", "P1", "P2", "P3", "DEEP"]},
                "project_id": {"type": "string", "description": "Stable project identifier for card sequences."},
                "project_prefix": {"type": "string", "description": "Uppercase card ID prefix, such as ALP."},
                "parent_id": {"type": "string"},
                "depends_on_ids": {"type": "array", "items": {"type": "string"}},
                "origin": {"type": "string"},
                "preset": {"type": "string", "description": "A preset name from presets.toml; defaults by playbook."},
                "model_override": {"type": "string", "description": "Explicit --model ID overriding preset."},
                "inject_prompt": {
                    "type": "string",
                    "description": "Playbook file such as prompts/implement.md. Task text goes in description.",
                },
                "isolation": {
                    "type": "string",
                    "enum": [*ISOLATION_MODES, *LEGACY_ISOLATION_MAP],
                    "description": "Defaults by playbook.",
                },
                "auto_start": {"type": "boolean"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "board_get_card",
        "description": "Get full card state and timeline.",
        "inputSchema": {
            "type": "object",
            "properties": {"card_id": {"type": "string"}},
            "required": ["card_id"],
        },
    },
    {
        "name": "board_respawn",
        "description": "Respawn a worker with an automatic Handoff Brief (preserves checkout by default).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "card_id": {"type": "string"},
                "new_preset": {"type": "string"},
                "reset_workspace": {"type": "boolean"},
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
            "Mergeable cards with unmerged checkouts, research/orchestrate/RCA/review/verifier cards, and "
            "decisions flagged needs_human_ack stay in needs_review until human review or merge."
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
]


def _card_config(args: dict[str, Any], *, review_playbook: str) -> tuple[str, str, str]:
    playbook = str(args.get("inject_prompt", DEFAULT_PLAYBOOK))
    if not (is_playbook_path(playbook) and load_prompt_text(playbook)):
        raise ValueError(
            f"inject_prompt must name an existing playbook such as {DEFAULT_PLAYBOOK}; "
            "put task instructions in description"
        )
    spec = card_type_for(playbook, review_playbook=review_playbook)
    preset = str(args.get("preset", spec.preset))
    presets = load_presets()
    if preset not in presets:
        raise ValueError(f"unknown preset {preset!r}; expected one of {', '.join(presets)}")
    isolation = normalize_isolation(str(args.get("isolation", spec.isolation)))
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
        settings = load_settings()
        preset, playbook, isolation = _card_config(args, review_playbook=settings.review.playbook)
        title = str(args["title"])
        own_card_id = os.environ.get(CARD_ID_ENV)
        max_siblings = settings.max_children_per_parent if own_card_id else None
        if own_card_id and os.environ.get(TAKEOVER_ENV) != "1":
            requested_parent = args.get("parent_id")
            if requested_parent is not None and str(requested_parent) != own_card_id:
                raise ValueError(
                    f"worker on {own_card_id} must attach children to {own_card_id}, not {requested_parent}"
                )
            parent_id: str | None = own_card_id
            origin = "agent_derived"
            trust = TrustLevel.MEDIUM
            auto_start = bool(args.get("auto_start", False)) and isolation == "ephemeral"
        else:
            parent_id = args.get("parent_id", own_card_id)
            origin = str(args.get("origin", "user_direct"))
            trust = TrustLevel.HIGH if origin == "user_direct" else TrustLevel.LOW
            auto_start = (
                bool(args.get("auto_start", False))
                and trust == TrustLevel.HIGH
                and check_trust_redline(title=title, trust=trust) is None
            )
        card = store.create_card(
            title=title,
            description=str(args.get("description", "")),
            priority=Priority(str(args.get("priority", "P1"))),
            status=CardStatus.AWAITING_APPROVAL,
            project_id=args.get("project_id"),
            project_prefix=args.get("project_prefix"),
            parent_id=parent_id,
            depends_on_ids=args.get("depends_on_ids"),
            auto_start=auto_start,
            origin=origin,
            trust=trust,
            preset=preset,
            model_override=str(args.get("model_override", "")),
            inject_prompt=playbook,
            isolation=isolation,
            max_siblings=max_siblings,
        )
        return {"card": card.to_dict()}
    if name == "board_get_card":
        cid = str(args["card_id"])
        found = store.get_card(cid)
        if found is None:
            raise ValueError(f"card {cid} not found")
        return {"card": found.to_dict(timeline=store.list_timeline(cid))}
    if name == "board_respawn":
        own_card_id = os.environ.get(CARD_ID_ENV)
        if own_card_id:
            raise ValueError(f"board_respawn is forbidden inside worker context ({own_card_id})")
        cid = str(args["card_id"])
        reset_ws = bool(args.get("reset_workspace", False))
        handoff = build_handoff_brief(
            store,
            card_id=cid,
            new_preset=args.get("new_preset"),
            reset_workspace=reset_ws,
            human_note=str(args.get("note", "")),
        )
        card = store.respawn_card(
            card_id=cid,
            new_preset=args.get("new_preset"),
            reset_workspace=reset_ws,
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
            continue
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
