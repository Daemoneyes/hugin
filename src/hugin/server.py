"""Localhost HTTP + SSE server for Hugin Dashboard."""

from __future__ import annotations

import json
import queue
import sys
import threading
import time
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from hugin.adapters import build_handoff_brief
from hugin.config import RuntimeSettings, load_presets, load_settings
from hugin.models import MERGE_RESOLVE_ATTEMPTS, Card, CardStatus, Priority, TrustLevel
from hugin.notifications import notify_human
from hugin.report import render_markdown, result_view
from hugin.runner import WorkerRunner
from hugin.store import BoardStore

SSE_SUBSCRIBER_QUEUE_SIZE = 64
SSE_KEEPALIVE_SECONDS = 25.0
ALLOWED_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
LONG_BRIEF_CHARACTERS = 500
LONG_BRIEF_LINES = 8
STATIC_DIR = Path(__file__).parent / "static"
STATIC_ASSETS = {"mermaid.min.js": "text/javascript; charset=utf-8"}
STATIC_CACHE_CONTROL = "public, max-age=86400, immutable"
DASHBOARD_CSP = (
    "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src 'self' data:; font-src 'self' data:; connect-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
DASHBOARD_HTML = (STATIC_DIR / "index.html").read_text(encoding="utf-8")

DEFAULT_PROMPTS = [
    ("prompts/rca.md", "prompts/rca.md (RCA · Full workspace + observability)"),
    ("prompts/implement.md", "prompts/implement.md (Implementation / Fix)"),
    ("prompts/orchestrate.md", "prompts/orchestrate.md (Lead Orchestrator · 1-level decomposition + fan-in)"),
    ("prompts/draft.md", "prompts/draft.md (Fast Draft / Spike)"),
    ("prompts/review.md", "prompts/review.md (Defensive Review / Risk Audit)"),
    ("prompts/research.md", "prompts/research.md (Technical Research / Options Comparison)"),
]

DEFAULT_ISOLATIONS = [
    ("ephemeral", "ephemeral (isolated · auto-clean after Done)"),
    ("mergeable", "mergeable (isolated · reviewable merge)"),
    ("direct", "direct (run on host · no CoW isolation)"),
]


def _is_allowed_origin(origin_header: str | None) -> bool:
    if not origin_header:
        return True
    parsed = urlparse(origin_header)
    return parsed.scheme in ("http", "https") and (parsed.hostname in ALLOWED_LOCAL_HOSTS)


class HuginHTTPServer(ThreadingHTTPServer):
    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        store: BoardStore,
        runner: WorkerRunner | None = None,
        config_dir: Path | None = None,
        settings: RuntimeSettings | None = None,
        enable_scheduler: bool = False,
        reconcile_on_start: bool = False,
    ) -> None:
        self.store = store
        self.runner = runner
        self.config_dir = config_dir
        self.settings = settings or load_settings(config_dir)
        self._sub_lock = threading.Lock()
        self._subscribers: list[queue.Queue[str]] = []
        self._stop_event = threading.Event()
        self._sched_thread: threading.Thread | None = None
        if self.runner is not None and self.runner.on_update is None:
            self.runner.on_update = lambda toast: self.broadcast("state", {"toast": toast})
        if reconcile_on_start:
            self.store.reconcile_orphaned_runs()
        super().__init__(server_address, _HuginRequestHandler)
        if enable_scheduler:
            self._sched_thread = threading.Thread(target=self._scheduler_loop, daemon=True, name="hugin-scheduler")
            self._sched_thread.start()

    def _scheduler_loop(self) -> None:
        last_maint = 0.0
        poll = max(0.2, self.settings.scheduler_poll_seconds)
        maint_every = max(10.0, self.settings.maintenance_interval_seconds)
        while not self._stop_event.wait(poll):
            if self.runner is not None:
                try:
                    dispatched = self.runner.dispatch_unclaimed_running_cards()
                    if dispatched > 0:
                        self.broadcast("state", {"toast": f"Dispatched {dispatched} queued card(s)"})
                except Exception:
                    print("[hugin-scheduler] dispatch tick failed:", file=sys.stderr)
                    traceback.print_exc(file=sys.stderr)
            now = time.monotonic()
            if now - last_maint >= maint_every:
                last_maint = now
                try:
                    res = self.store.run_maintenance(self.settings)
                    if res["archived_done"] > 0 or res["dimmed_blocked"] > 0:
                        self.broadcast("state", {"toast": None})
                except Exception:
                    print("[hugin-scheduler] maintenance tick failed:", file=sys.stderr)
                    traceback.print_exc(file=sys.stderr)

    def server_close(self) -> None:
        self._stop_event.set()
        super().server_close()

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=SSE_SUBSCRIBER_QUEUE_SIZE)
        with self._sub_lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._sub_lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def broadcast(self, event_name: str, payload: dict[str, Any]) -> None:
        msg = f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        with self._sub_lock:
            dead: list[queue.Queue[str]] = []
            for q in self._subscribers:
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._subscribers.remove(q)

    def _card_view(self, card: Card) -> dict[str, Any]:
        tl = self.store.list_timeline(card.id)
        data = card.to_dict(timeline=tl)
        data["description_html"] = render_markdown(card.description)
        data["description_long"] = (
            len(card.description) > LONG_BRIEF_CHARACTERS or card.description.count("\n") > LONG_BRIEF_LINES
        )
        data["timeline"] = [{**entry.to_dict(), "text_html": render_markdown(entry.text)} for entry in tl]
        data["mergeable"] = self.runner is not None and self.runner.is_mergeable(card)
        data["result"] = result_view(card)
        return data

    def archive(self, *, project: str = "", kind: str = "", query: str = "") -> dict[str, Any]:
        kind = kind.upper()
        needle = query.casefold()
        return {
            "cards": [
                self._card_view(c)
                for c in self.store.list_finished_cards()
                if (not project or c.project_id == project)
                and (not kind or c.kind == kind)
                and (not needle or any(needle in text.casefold() for text in (c.id, c.title, c.description)))
            ]
        }

    def snapshot(self) -> dict[str, Any]:
        preset_specs = load_presets(self.config_dir)
        return {
            "review_mode": self.settings.review.mode,
            "review_models": list(self.settings.review.models),
            "cards": [self._card_view(c) for c in self.store.list_cards(include_archived=False)],
            "presets": [[p.name, p.label] for p in preset_specs.values()],
            "prompts": DEFAULT_PROMPTS,
            "isolations": DEFAULT_ISOLATIONS,
            "projects": [project.to_dict() for project in self.store.list_projects()],
            "merge_attempts": MERGE_RESOLVE_ATTEMPTS,
        }


class _HuginRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: HuginHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: HTTPStatus, data: dict[str, Any]) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_static(self, name: str) -> None:
        content_type = STATIC_ASSETS.get(name)
        if content_type is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "not found"})
            return
        raw = (STATIC_DIR / name).read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", STATIC_CACHE_CONTROL)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        out: dict[str, Any] = json.loads(raw.decode("utf-8"))
        return out

    def do_GET(self) -> None:
        url = urlparse(self.path)
        path = url.path
        if path in ("/", "/index.html"):
            raw = DASHBOARD_HTML.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Security-Policy", DASHBOARD_CSP)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if path.startswith("/static/"):
            self._send_static(path.removeprefix("/static/"))
            return
        if path == "/api/state":
            self._send_json(HTTPStatus.OK, self.server.snapshot())
            return
        if path == "/api/archive":
            params = {key: values[0] for key, values in parse_qs(url.query).items()}
            self._send_json(
                HTTPStatus.OK,
                self.server.archive(
                    project=params.get("project", ""), kind=params.get("kind", ""), query=params.get("q", "")
                ),
            )
            return
        if path.startswith("/api/output/"):
            cid = path.removeprefix("/api/output/")
            card = self.server.store.get_card(cid)
            if card is None or not card.last_output_path:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "content": ""})
                return
            p = Path(card.last_output_path)
            content = p.read_text(encoding="utf-8") if p.exists() else ""
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "path": str(p), "content": content, "html": render_markdown(content)},
            )
            return
        if path == "/api/events":
            self.close_connection = True
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            q = self.server.subscribe()
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    try:
                        msg = q.get(timeout=SSE_KEEPALIVE_SECONDS)
                        self.wfile.write(msg.encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                self.server.unsubscribe(q)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "not found"})

    def do_POST(self) -> None:
        if not _is_allowed_origin(self.headers.get("Origin")):
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "message": "disallowed origin"})
            return

        path = urlparse(self.path).path
        try:
            body = self._read_json()
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(exc)})
            return

        store = self.server.store
        extra_resp: dict[str, Any] = {}
        try:
            if path == "/api/cards":
                card = store.create_card(
                    title=str(body["title"]),
                    description=str(body.get("description", "")),
                    workspace_dir=str(body.get("workspace_dir", "")),
                    project_id=str(body["project_id"]) if body.get("project_id") is not None else None,
                    project_prefix=str(body["project_prefix"]) if body.get("project_prefix") is not None else None,
                    priority=Priority(str(body.get("priority", "P1"))),
                    status=CardStatus(str(body.get("status", "awaiting_approval"))),
                    preset=str(body.get("preset", "standard")),
                    model_override=str(body.get("model_override", "")),
                    inject_prompt=str(body.get("inject_prompt", "prompts/implement.md")),
                    isolation=str(body.get("isolation", "mergeable")),
                )
                extra_resp["card"] = card.to_dict()
                self.server.broadcast("state", {"toast": f"Created {card.id}"})
            elif path == "/api/approve":
                cid = str(body["card_id"])
                store.approve_card(
                    card_id=cid,
                    preset=body.get("preset"),
                    inject_prompt=body.get("inject_prompt"),
                    isolation=body.get("isolation"),
                    comment=str(body.get("comment", "")),
                )
                self.server.broadcast("state", {"toast": f"{cid} approved"})
                if self.server.runner is not None:
                    self.server.runner.dispatch(cid)
            elif path == "/api/reject":
                cid = str(body["card_id"])
                if self.server.runner is not None:
                    self.server.runner.reject_card(cid, comment=str(body.get("comment", "")))
                else:
                    rejected = store.reject_card(cid, comment=str(body.get("comment", "")))
                    notify_human(self.server.settings.notify_cmd, rejected)
                self.server.broadcast("state", {"toast": f"{cid} rejected"})
            elif path == "/api/comment":
                cid = str(body["card_id"])
                text = str(body["text"])
                commented = store.get_card(cid)
                if commented is not None and (
                    commented.awaiting_decision
                    or commented.status in (CardStatus.NEEDS_REVIEW, CardStatus.BLOCKED)
                ):
                    if self.server.runner is not None:
                        self.server.runner.unblock_card(cid, note=text)
                    else:
                        store.unblock_card(cid, note=text)
                    self.server.broadcast("state", {"toast": f"{cid} resumed with follow-up"})
                else:
                    raise ValueError(f"{cid} is not awaiting reply or resumable")
            elif path == "/api/action":
                kind = str(body.get("kind", ""))
                cid = str(body.get("card_id", ""))
                if kind in ("force_done", "accept_done"):
                    if self.server.runner is not None:
                        self.server.runner.complete_card(cid, note=str(body.get("note", "")))
                    else:
                        store.force_done(cid, note=str(body.get("note", "")))
                    self.server.broadcast("state", {"toast": f"{cid} Done"})
                elif kind == "merge_done":
                    if self.server.runner is None:
                        raise ValueError("merging needs a worker runner")
                    self.server.runner.merge_card(cid)
                    self.server.broadcast("state", {"toast": f"{cid} queued for merge"})
                elif kind == "block":
                    reason = str(body.get("reason", "Blocked by human"))
                    if self.server.runner is not None:
                        self.server.runner.block_card(cid, reason=reason)
                    else:
                        blocked = store.block_card(cid, reason=reason)
                        notify_human(self.server.settings.notify_cmd, blocked)
                    self.server.broadcast("state", {"toast": f"{cid} Blocked"})
                elif kind == "unblock":
                    note = str(body.get("note", "Continue"))
                    if self.server.runner is not None:
                        self.server.runner.unblock_card(cid, note=note)
                    else:
                        store.unblock_card(cid, note=note)
                    self.server.broadcast("state", {"toast": f"{cid} Unblocked & resumed"})
                elif kind == "stop":
                    if self.server.runner is not None:
                        self.server.runner.stop_worker(cid)
                    self.server.broadcast("state", {"toast": f"{cid} stopped"})
                elif kind == "deep_review":
                    model = str(body.get("model", "")) or None
                    if self.server.runner is not None:
                        child = self.server.runner.spawn_review_child(cid, model=model, origin="user_direct")
                    else:
                        parent = store.get_card(cid)
                        if parent is None:
                            raise ValueError(f"card {cid} not found")
                        if parent.status != CardStatus.NEEDS_REVIEW:
                            raise ValueError(f"card {cid} is not ready for review")
                        review = self.server.settings.review
                        if review.mode == "off":
                            raise ValueError("review.mode is off")
                        child = store.create_card(
                            title=f"Deep review: {parent.title}",
                            description=f"Read-only review child of {parent.id}.",
                            workspace_dir=parent.active_checkout_path or parent.workspace_dir,
                            project_id=parent.project_id,
                            project_prefix=parent.project_prefix,
                            priority=Priority.DEEP,
                            status=CardStatus.RUNNING,
                            parent_id=parent.id,
                            preset=parent.preset,
                            model_override=model or review.primary_model,
                            inject_prompt=review.playbook,
                            isolation="ephemeral",
                            origin="user_direct",
                        )
                    extra_resp["child_card_id"] = child.id
                    self.server.broadcast("state", {"toast": f"Deep review created: {child.id}"})
                elif kind == "respawn":
                    new_preset = body.get("preset")
                    reset_ws = bool(body.get("reset_workspace", False))
                    note = str(body.get("note", ""))
                    if self.server.runner is not None:
                        self.server.runner.respawn(
                            cid, new_preset=new_preset, reset_workspace=reset_ws, note=note
                        )
                    else:
                        handoff = build_handoff_brief(
                            store, card_id=cid, new_preset=new_preset, reset_workspace=reset_ws, human_note=note
                        )
                        store.respawn_card(
                            card_id=cid, new_preset=new_preset, reset_workspace=reset_ws, handoff=handoff
                        )
                    self.server.broadcast("state", {"toast": f"{cid} respawned"})
                elif kind == "takeover":
                    if self.server.runner is not None:
                        res = self.server.runner.takeover_card(cid)
                        extra_resp["takeover"] = res
                        self.server.broadcast("state", {"toast": f"Takeover ({res['mode']})"})
                    else:
                        target_card = store.get_card(cid)
                        if target_card is None:
                            raise ValueError(f"card {cid} not found")
                        cmd = f"omp --resume={target_card.session_id}"
                        store.append_timeline(cid, kind="human", actor="You (Takeover)", text=cmd, trust=TrustLevel.HIGH)
                        extra_resp["takeover"] = {"mode": "command_only", "command": cmd}
                        self.server.broadcast("state", {"toast": cmd})
                else:
                    raise ValueError(f"unknown action {kind}")
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "message": "not found"})
                return
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "message": str(exc)})
            return

        self._send_json(HTTPStatus.OK, {"ok": True, **extra_resp})
