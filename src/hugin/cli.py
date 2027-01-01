"""Hugin CLI entry point: serve | watch | mcp | bench | export | init-config | install-omp."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Collection, Iterator, Mapping
from pathlib import Path
from typing import Any

from hugin.adapters import OmpAdapter
from hugin.bench import run_smoke_suite
from hugin.config import default_config_dir, init_user_config
from hugin.mcp_server import serve_mcp_stdio
from hugin.models import CARD_ID_ENV, TAKEOVER_ENV
from hugin.runner import WorkerRunner
from hugin.server import HuginHTTPServer
from hugin.service import install_service, service_action
from hugin.store import BoardStore

DEFAULT_HUGIN_URL = "http://127.0.0.1:18765"
DEFAULT_WATCH_STATES = "needs_review,blocked,done,resolving_conflict"
WATCH_TIMEOUT_EXIT_CODE = 8
SSE_RECONNECT_SECONDS = 1.0
SSE_SOCKET_TIMEOUT_SECONDS = 30.0


def _default_db() -> Path:
    return Path.home() / ".local" / "share" / "hugin" / "hugin.sqlite"


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def parse_watch_states(value: str) -> frozenset[str]:
    """Parse a comma-separated watch state list."""
    states = frozenset(part.strip() for part in value.split(",") if part.strip())
    if not states:
        raise ValueError("--states must contain at least one card status")
    return states


def _card_map(state: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    cards = state.get("cards", [])
    if not isinstance(cards, list):
        return {}
    result: dict[str, Mapping[str, Any]] = {}
    for card in cards:
        if not isinstance(card, dict):
            continue
        card_id = card.get("id")
        if isinstance(card_id, str):
            result[card_id] = card
    return result


def _fetch_card_state(url: str, timeout: float) -> dict[str, Any]:
    state_url = f"{url.rstrip('/')}/api/state"
    request = urllib.request.Request(state_url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload: dict[str, Any] = json.loads(response.read().decode("utf-8"))
        return payload


def detect_card_transitions(
    previous: Mapping[str, Mapping[str, Any]],
    current: Mapping[str, Mapping[str, Any]],
    target_states: Collection[str],
    card_filters: Collection[str],
) -> list[dict[str, Any]]:
    """Detect cards that entered a target state since the previous snapshot."""
    emitted: list[dict[str, Any]] = []
    for card_id, card in current.items():
        if card_filters and card_id not in card_filters:
            continue
        to_status = card.get("status")
        if not isinstance(to_status, str) or to_status not in target_states:
            continue
        previous_card = previous.get(card_id)
        from_status = previous_card.get("status") if previous_card is not None else None
        if from_status == to_status:
            continue

        result = card.get("result")
        result_summary = ""
        if isinstance(result, dict):
            result_value = result.get("summary")
            if isinstance(result_value, str):
                result_summary = result_value
        top_summary = card.get("summary")
        if not isinstance(top_summary, str):
            top_summary = ""
        evidence = card.get("evidence")
        evidence_summary = ""
        if isinstance(evidence, dict):
            evidence_value = evidence.get("summary")
            if isinstance(evidence_value, str):
                evidence_summary = evidence_value

        pr_url = card.get("pr_url")
        if not isinstance(pr_url, str) and isinstance(result, dict):
            result_pr_url = result.get("pr_url")
            pr_url = result_pr_url if isinstance(result_pr_url, str) else None
        elif not isinstance(pr_url, str):
            pr_url = None
        ts_value = card.get("status_changed_at")
        ts = float(ts_value) if isinstance(ts_value, (int, float)) else time.time()
        emitted.append(
            {
                "card_id": card_id,
                "from_status": from_status,
                "to_status": to_status,
                "title": str(card.get("title", "")),
                "kind": str(card.get("kind", "")),
                "pr_url": pr_url,
                "summary": top_summary or result_summary or evidence_summary or str(card.get("blocked_reason", "")),
                "ts": ts,
            }
        )
    return emitted


def format_watch_event(event: Mapping[str, Any], *, json_output: bool) -> str:
    """Format one matching transition for stdout."""
    if json_output:
        payload = {
            "card_id": event["card_id"],
            "from_status": event["from_status"],
            "to_status": event["to_status"],
            "title": event["title"],
            "kind": event["kind"],
            "pr_url": event["pr_url"],
            "summary": event["summary"],
            "ts": event["ts"],
        }
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    old_status = event["from_status"] if event["from_status"] is not None else "(new)"
    return f"{event['card_id']} {old_status} -> {event['to_status']}: {event['title']}"


def _parse_sse_event(lines: list[str]) -> tuple[str | None, str]:
    event_name: str | None = None
    data_lines: list[str] = []
    for line in lines:
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    return event_name, "\n".join(data_lines)


def _sse_events(response: Any) -> Iterator[tuple[str | None, str]]:
    block: list[str] = []
    for raw_line in response:
        if isinstance(raw_line, bytes):
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        else:
            line = str(raw_line).rstrip("\r\n")
        if line == "":
            if block:
                event_name, data = _parse_sse_event(block)
                yield event_name, data
                block = []
        elif not line.startswith(":"):
            block.append(line)


def watch_events(
    *,
    url: str,
    card_ids: Collection[str],
    states: Collection[str],
    once: bool,
    timeout: float,
    json_output: bool,
) -> int:
    """Watch card state transitions until a match, timeout, or interruption."""
    started = time.monotonic()

    def remaining() -> float:
        if timeout <= 0:
            return 0.0
        left = timeout - (time.monotonic() - started)
        return max(0.0, left)

    try:
        initial_timeout = remaining() if timeout > 0 else SSE_SOCKET_TIMEOUT_SECONDS
        initial_state = _fetch_card_state(url, initial_timeout)
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        if timeout > 0 and remaining() <= 0:
            return WATCH_TIMEOUT_EXIT_CODE
        print(f"hugin watch: unable to fetch initial state: {exc}", file=sys.stderr)
        return 1

    previous = _card_map(initial_state)
    while True:
        if timeout > 0:
            left = remaining()
            if left <= 0:
                return WATCH_TIMEOUT_EXIT_CODE
            read_timeout = min(SSE_SOCKET_TIMEOUT_SECONDS, left)
        else:
            read_timeout = SSE_SOCKET_TIMEOUT_SECONDS

        try:
            events_url = f"{url.rstrip('/')}/api/events"
            request = urllib.request.Request(events_url, headers={"Accept": "text/event-stream"})
            with urllib.request.urlopen(request, timeout=read_timeout) as response:
                for event_name, _data in _sse_events(response):
                    if timeout > 0 and remaining() <= 0:
                        return WATCH_TIMEOUT_EXIT_CODE
                    if event_name != "state":
                        continue
                    state_timeout = remaining() if timeout > 0 else SSE_SOCKET_TIMEOUT_SECONDS
                    current_state = _fetch_card_state(url, state_timeout)
                    current = _card_map(current_state)
                    transitions = detect_card_transitions(previous, current, states, card_ids)
                    previous = current
                    for transition in transitions:
                        print(format_watch_event(transition, json_output=json_output), flush=True)
                        if once:
                            return 0
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError):
            if timeout > 0 and remaining() <= 0:
                return WATCH_TIMEOUT_EXIT_CODE

        if timeout > 0:
            left = remaining()
            if left <= 0:
                return WATCH_TIMEOUT_EXIT_CODE
            time.sleep(min(SSE_RECONNECT_SECONDS, left))
        else:
            time.sleep(SSE_RECONNECT_SECONDS)


def _install_omp_integration(db_path: Path) -> dict[str, Any]:
    omp_dir = Path.home() / ".omp" / "agent"
    omp_dir.mkdir(parents=True, exist_ok=True)
    mcp_path = omp_dir / "mcp.json"
    mcp_data: dict[str, Any] = {}
    if mcp_path.exists():
        mcp_data = json.loads(mcp_path.read_text(encoding="utf-8"))
    servers = mcp_data.setdefault("mcpServers", {})
    servers["hugin"] = {
        "command": sys.executable,
        "args": ["-m", "hugin.cli", "mcp", "--db", str(db_path)],
        # Declaring it gives each card's session its own server process with the right identity.
        "env": {
            CARD_ID_ENV: f"${{{CARD_ID_ENV}:-}}",
            TAKEOVER_ENV: f"${{{TAKEOVER_ENV}:-}}",
        },
    }
    mcp_path.write_text(json.dumps(mcp_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    ext_src = _repo_root() / "integrations" / "omp" / "hugin-extension"
    ext_dst = omp_dir / "extensions" / "hugin"
    ext_dst.parent.mkdir(parents=True, exist_ok=True)
    if ext_dst.is_symlink() or ext_dst.exists():
        if ext_dst.is_symlink():
            ext_dst.unlink()
    if ext_src.exists() and not ext_dst.exists():
        os.symlink(ext_src, ext_dst)

    skill_src = _repo_root() / "integrations" / "omp" / "hugin-orchestrator"
    skill_dst = omp_dir / "skills" / "hugin-orchestrator"
    skill_dst.parent.mkdir(parents=True, exist_ok=True)
    if skill_dst.is_symlink():
        skill_dst.unlink()
    if skill_src.exists() and not skill_dst.exists():
        os.symlink(skill_src, skill_dst)

    cli_src = Path(sys.executable).parent / "hugin"
    cli_dst = Path.home() / ".local" / "bin" / "hugin"
    cli_dst.parent.mkdir(parents=True, exist_ok=True)
    if cli_dst.is_symlink():
        cli_dst.unlink()
    if cli_src.exists() and not cli_dst.exists():
        os.symlink(cli_src, cli_dst)
    return {
        "mcp_json": str(mcp_path),
        "extension_link": str(ext_dst),
        "extension_target": str(ext_src),
        "skill_link": str(skill_dst),
        "skill_target": str(skill_src),
        "cli_link": str(cli_dst),
        "cli_target": str(cli_src),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hugin", description="Hugin multi-agent task orchestration board")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Run local HTTP+SSE Dashboard server")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=18765)
    p_serve.add_argument("--db", type=Path, default=_default_db())
    p_serve.add_argument("--workspace", type=Path, default=Path.cwd())
    p_serve.add_argument("--config-dir", type=Path, default=default_config_dir())
    p_serve.add_argument("--live", action="store_true", help="Execute real headless omp workers on approve/respawn")
    p_serve.add_argument("--project-id", "--project", dest="project_id", default=None)
    p_serve.add_argument("--project-prefix", "--prefix", dest="project_prefix", default=None)

    p_watch = sub.add_parser("watch", help="Wait for Hugin card state transitions over SSE")
    p_watch.add_argument("--url", default=DEFAULT_HUGIN_URL, help="Hugin server base URL")
    p_watch.add_argument("--card", action="append", default=[], help="Repeatable card ID filter")
    p_watch.add_argument("--states", default=DEFAULT_WATCH_STATES, help="Comma-separated target states")
    p_watch.add_argument("--once", action="store_true", help="Exit after the first matching transition")
    p_watch.add_argument("--timeout", type=float, default=0.0, help="Finite deadline in seconds; 0 means no limit")
    p_watch.add_argument("--json", dest="json_output", action="store_true", help="Emit compact JSON lines")

    p_mcp = sub.add_parser("mcp", help="Run JSON-RPC 2.0 MCP server over stdio")
    p_mcp.add_argument("--db", type=Path, default=_default_db())
    p_mcp.add_argument("--project-id", "--project", dest="project_id", default=None)
    p_mcp.add_argument("--project-prefix", "--prefix", dest="project_prefix", default=None)

    p_bench = sub.add_parser("bench", help="Run WaitBench-inspired coordination benchmark")
    p_bench.add_argument("--suite", choices=["smoke"], default="smoke")

    p_exp = sub.add_parser("export", help="Export board cards as plain-text Markdown + JSONL")
    p_exp.add_argument("--db", type=Path, default=_default_db())
    p_exp.add_argument("--out", type=Path, default=Path(".hugin/export"))
    p_exp.add_argument("--project-id", "--project", dest="project_id", default=None)
    p_exp.add_argument("--project-prefix", "--prefix", dest="project_prefix", default=None)

    p_init = sub.add_parser("init-config", help="Initialize ~/.config/hugin/ presets, routes, and soft prompts")
    p_init.add_argument("--config-dir", type=Path, default=default_config_dir())
    p_init.add_argument("--force", action="store_true")

    p_omp = sub.add_parser(
        "install-omp",
        help="Register hugin MCP, /hugin extension, and orchestrator skill in ~/.omp/agent/",
    )
    p_omp.add_argument("--db", type=Path, default=_default_db())

    p_svc = sub.add_parser("service", help="Manage cross-platform user background service (macOS/Linux/Windows)")
    p_svc.add_argument("action", choices=["install", "status", "restart", "stop", "uninstall"])
    p_svc.add_argument("--host", default="127.0.0.1")
    p_svc.add_argument("--port", type=int, default=18765)
    p_svc.add_argument("--workspace", type=Path, default=Path.home() / "workspace")
    p_svc.add_argument("--db", type=Path, default=_default_db())

    args = parser.parse_args(argv)

    if args.command == "watch":
        if args.timeout < 0:
            parser.error("--timeout must be zero or a positive number")
        try:
            states = parse_watch_states(args.states)
        except ValueError as exc:
            parser.error(str(exc))
        return watch_events(
            url=args.url,
            card_ids=set(args.card),
            states=states,
            once=args.once,
            timeout=args.timeout,
            json_output=args.json_output,
        )

    if args.command == "serve":
        store = BoardStore(
            args.db, project_id=args.project_id, project_prefix=args.project_prefix, config_dir=args.config_dir
        )
        adapter = OmpAdapter(live=args.live, config_dir=args.config_dir)
        runner = WorkerRunner(
            store=store,
            adapter=adapter,
            workspace_dir=args.workspace,
            config_dir=args.config_dir,
        )
        srv = HuginHTTPServer(
            (args.host, args.port),
            store=store,
            runner=runner,
            config_dir=args.config_dir,
            enable_scheduler=True,
            reconcile_on_start=True,
        )
        mode = "LIVE omp" if args.live else "dry-run"
        print(f"Hugin listening on http://{args.host}:{args.port} (db={args.db}, mode={mode})", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
            store.close()
        return 0

    if args.command == "mcp":
        store = BoardStore(args.db, project_id=args.project_id, project_prefix=args.project_prefix)
        try:
            serve_mcp_stdio(store)
        finally:
            store.close()
        return 0

    if args.command == "bench":
        report = run_smoke_suite()
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0 if report["all_passed"] else 1

    if args.command == "export":
        store = BoardStore(args.db, project_id=args.project_id, project_prefix=args.project_prefix)
        try:
            written = store.export_plain_text(args.out)
            print(f"Exported {len(written)} files to {args.out}")
        finally:
            store.close()
        return 0

    if args.command == "init-config":
        copied = init_user_config(args.config_dir, overwrite=args.force)
        print(f"Initialized {len(copied)} config files in {args.config_dir}")
        return 0

    if args.command == "install-omp":
        init_user_config()
        res = _install_omp_integration(args.db)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.command == "service":
        if args.action == "install":
            init_user_config()
            res = install_service(
                host=args.host,
                port=args.port,
                workspace=args.workspace,
                db_path=args.db,
                live=True,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        res = service_action(args.action)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
