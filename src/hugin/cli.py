"""Hugin CLI entry point: serve | mcp | bench | export | init-config | install-omp."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from hugin.adapters import OmpAdapter
from hugin.bench import run_smoke_suite
from hugin.config import default_config_dir, init_user_config
from hugin.mcp_server import serve_mcp_stdio
from hugin.models import CARD_ID_ENV
from hugin.runner import WorkerRunner
from hugin.server import HuginHTTPServer
from hugin.service import install_service, service_action
from hugin.store import BoardStore


def _default_db() -> Path:
    return Path.home() / ".local" / "share" / "hugin" / "hugin.sqlite"


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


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
        "env": {CARD_ID_ENV: f"${{{CARD_ID_ENV}:-}}"},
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
    return {
        "mcp_json": str(mcp_path),
        "extension_link": str(ext_dst),
        "extension_target": str(ext_src),
        "skill_link": str(skill_dst),
        "skill_target": str(skill_src),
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

    if args.command == "serve":
        store = BoardStore(args.db, project_id=args.project_id, project_prefix=args.project_prefix)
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
