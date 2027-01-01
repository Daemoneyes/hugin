"""Session backends: where a card worker's turn runs (a Tern sidebar session or a headless subprocess).

This is adapter-layer code. The runner only knows the `SessionBackend` interface; completion is
reported through a turn-report file, SQLite card state and persisted logs, never through terminal UI.

Turn report contract (written atomically by the harness when a turn ends):
`{"stop_reason": "stop" | "error" | ..., "text": "<final answer>", "error": "<message>"}`
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hugin.adapters import HarnessAdapter, InteractiveHarnessAdapter, WorkerRunResult
from hugin.card_types import card_type_for
from hugin.config import RuntimeSettings
from hugin.models import Card

TERN_CLI_TIMEOUT_SECONDS = 10.0
TERN_INSPECT_CACHE_SECONDS = 10.0

# Session names read `<project>/<tag>-<slug>--<CARD-ID>` in Tern's narrow sidebar.
SLUG_MAX_CHARS = 30
SLUG_MAX_WORDS = 4  # a `PR #123` reference counts as two

_TITLE_PREFIX = re.compile(r"^\s*(research|review|direct|fix|feat|chore|docs|spike)(?:\([^)]*\))?(?::|\s|$)", re.I)
_TITLE_TAGS = {"research": "res", "review": "rev", "direct": "dir"}
_PLAYBOOK_TAGS = {"research.md": "res", "review.md": "rev", "orchestrate.md": "orch"}
# A tag is dropped when the project name already says it.
_TAG_MEANINGS = {"res": "research", "rev": "review", "orch": "orchestrate"}
_PR_REFERENCE = re.compile(r"\bpr\s*#\s*(\d+)")
_SLUG_STOPWORDS = frozenset(
    "a an and are as at be by for from how in into is it of on or should the to vs versus "
    "what whether why with frontier automated agentic".split()
)
# Parent folders that say nothing about which organization a repository belongs to.
_GENERIC_PARENT_DIRS = frozenset({"", "workspace", "checkouts", "worktrees", "users"})

_tern_inspect_lock = threading.Lock()
_tern_inspect_cached_at: float | None = None
_tern_inspect_cached_state: dict[str, Any] | None = None


def _reset_tern_inspect_cache() -> None:
    """Clear the shared Tern snapshot; primarily used between isolated test runs."""
    global _tern_inspect_cached_at, _tern_inspect_cached_state
    with _tern_inspect_lock:
        _tern_inspect_cached_at = None
        _tern_inspect_cached_state = None


def _invalidate_tern_inspect_cache() -> None:
    _reset_tern_inspect_cache()


class SessionBackend(ABC):
    """Starts, focuses and stops the worker session of a card."""

    name: str

    @abstractmethod
    def can_start(self, card: Card) -> bool:
        """Whether this backend can host a new worker turn for the card right now."""

    @abstractmethod
    def start(
        self,
        card: Card,
        *,
        cwd: str,
        prompt: str,
        resume: bool,
        report_path: Path,
        cancel: threading.Event,
        on_pid: Callable[[int], None],
    ) -> WorkerRunResult:
        """Run one worker turn and block until it ends or `cancel` is set."""

    def has_live_session(self, card_id: str) -> bool:
        """Whether a human can switch to a running session of this card without restarting it."""
        return False

    def focus(self, card: Card, *, cwd: str) -> dict[str, str] | None:
        """Bring the card's session in front of the human; None if this backend cannot show one."""
        return None

    @abstractmethod
    def stop(self, card_id: str) -> bool:
        """End the card's session; True if there was one."""


class SubprocessBackend(SessionBackend):
    """Headless worker process owned by the Hugin server."""

    name = "headless"

    def __init__(self, adapter: HarnessAdapter, settings: RuntimeSettings) -> None:
        self._adapter = adapter
        self._settings = settings
        self._lock = threading.Lock()
        self._procs: dict[str, set[subprocess.Popen[str]]] = {}

    def can_start(self, card: Card) -> bool:
        return True

    def start(
        self,
        card: Card,
        *,
        cwd: str,
        prompt: str,
        resume: bool,
        report_path: Path,
        cancel: threading.Event,
        on_pid: Callable[[int], None],
    ) -> WorkerRunResult:
        spawned: list[subprocess.Popen[str]] = []

        def _on_spawn(proc: subprocess.Popen[str]) -> None:
            spawned.append(proc)
            with self._lock:
                self._procs.setdefault(card.id, set()).add(proc)
            # A stop that arrived before the process existed found nothing to kill.
            if cancel.is_set():
                self._terminate(proc)
            on_pid(proc.pid)

        try:
            return self._adapter.run_card(card, cwd=cwd, prompt=prompt, resume=resume, on_spawn=_on_spawn)
        finally:
            with self._lock:
                live = self._procs.get(card.id)
                if live is not None:
                    live.difference_update(spawned)
                    if not live:
                        del self._procs[card.id]

    def stop(self, card_id: str) -> bool:
        with self._lock:
            procs = list(self._procs.get(card_id, ()))
        return any([self._terminate(proc) for proc in procs])

    def _terminate(self, proc: subprocess.Popen[str]) -> bool:
        """Stop a worker process group (SIGTERM, then SIGKILL after the grace window)."""
        if proc.poll() is not None:
            return False
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except ProcessLookupError:
            return False
        try:
            proc.wait(timeout=self._settings.graceful_stop_seconds)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
        return True


@dataclass(slots=True)
class _Block:
    session: str  # empty when another window shows the block
    id: int
    exit_status: int | None


def _safe_card_id(card_id: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in card_id.lower())


def _safe_project(name: str) -> str:
    # A leading dash would read as a CLI flag, and `/` separates the project from the rest.
    return re.sub(r"[^\w.-]+", "-", name.lower()).strip("-.")


def _project_label(card: Card) -> str:
    if card.project_id != "default" and (label := _safe_project(card.project_id)):
        return label
    repo = Path(card.workspace_dir)
    org = repo.parent.name
    if repo.name and org.lower() not in _GENERIC_PARENT_DIRS:
        return _safe_project(f"{org}-{repo.name}")
    return _safe_project(card.project_prefix)


def _slug(text: str) -> str:
    slug = ""
    budget = SLUG_MAX_WORDS
    for word in re.findall(r"[^\W_]+", _PR_REFERENCE.sub(r"pr\1", text.lower())):
        if word in _SLUG_STOPWORDS:
            continue
        budget -= 2 if re.fullmatch(r"pr\d+", word) else 1
        joined = f"{slug}-{word}" if slug else word[:SLUG_MAX_CHARS]
        if budget < 0 or len(joined) > SLUG_MAX_CHARS:
            break
        slug = joined
    return slug


def _session_name(card: Card) -> str:
    project = _project_label(card)
    prefix = _TITLE_PREFIX.match(card.title)
    if prefix is not None:
        word = prefix[1].lower()
        tag = _TITLE_TAGS.get(word, word)
        title = card.title[prefix.end() :]
    else:
        tag = _PLAYBOOK_TAGS.get(Path(card.inject_prompt).name, "")
        title = card.title
    if project in (tag, _TAG_MEANINGS.get(tag)):
        tag = ""
    anchor = _safe_card_id(card.id).upper()
    leaf = "-".join(part for part in (tag, _slug(title)) if part)
    return f"{project}/{leaf}--{anchor}" if leaf else f"{project}/{anchor}"


def _session_matches_card(session_name: str, card_id: str) -> bool:
    """Whether a session name belongs to the card, including `hugin-<id>` names of earlier releases."""
    name = session_name.lower()
    safe = _safe_card_id(card_id)
    return name == f"hugin-{safe}" or name.endswith((f"--{safe}", f"/{safe}"))


def shell_command(argv: list[str], *, cwd: str) -> str:
    """Copy-pasteable command that reopens a session from any shell."""
    return f"cd {shlex.quote(cwd)} && {shlex.join(argv)}"


def _tern(*args: str) -> subprocess.CompletedProcess[str] | None:
    """Run one `tern` CLI command; None when the CLI is missing or hangs."""
    binary = shutil.which("tern")
    if binary is None:
        return None
    try:
        return subprocess.run(
            [binary, *args], text=True, capture_output=True, timeout=TERN_CLI_TIMEOUT_SECONDS, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _succeeded(proc: subprocess.CompletedProcess[str] | None) -> bool:
    return proc is not None and proc.returncode == 0


def _inspect() -> dict[str, Any] | None:
    """The daemon's sessions, panes and clients; cached globally for 10 seconds."""
    global _tern_inspect_cached_at, _tern_inspect_cached_state
    now = time.monotonic()
    with _tern_inspect_lock:
        if (
            _tern_inspect_cached_at is not None
            and now - _tern_inspect_cached_at < TERN_INSPECT_CACHE_SECONDS
        ):
            return _tern_inspect_cached_state

        proc = _tern("inspect", "--json")
        state: dict[str, Any] | None = None
        if proc is not None and proc.returncode == 0:
            try:
                state = json.loads(proc.stdout)
            except json.JSONDecodeError:
                state = None
        _tern_inspect_cached_at = time.monotonic()
        _tern_inspect_cached_state = state
        return state


def _list_blocks() -> list[_Block] | None:
    """Blocks of every window; None when Tern cannot be reached."""
    state = _inspect()
    if state is None:
        return None
    # `sessions` covers only the current window, `panes` covers all of them.
    names = {
        block["id"]: session["name"]
        for session in state["sessions"]
        for tab in session["tabs"]
        for block in tab["blocks"]
    }
    return [
        _Block(session=names.get(pane["pane"], ""), id=pane["pane"], exit_status=pane["exited"])
        for pane in state["panes"]
    ]


def _tern_in_any_window(*args: str) -> bool:
    """Run a session or block command, retrying in each window: a command only sees one of them."""
    if _succeeded(_tern(*args)):
        return True
    state = _inspect()
    windows = sorted({client["window"] for client in state["clients"]}) if state is not None else []
    return any(_succeeded(_tern(*args, "--window", window)) for window in windows)


class TernSessionBackend(SessionBackend):
    """Interactive harness session in Tern's sidebar; the human can switch to it at any time."""

    name = "Tern session"

    def __init__(self, adapter: InteractiveHarnessAdapter, settings: RuntimeSettings) -> None:
        self._adapter = adapter
        self._settings = settings
        self._lock = threading.Lock()
        self._blocks: dict[str, int] = {}
        # Names of the sessions opened per card, to report a block that another window shows.
        self._session_names: dict[str, str] = {}
        # Serialises session creation with teardown, so a stop never misses a session being opened.
        self._lifecycle = threading.Lock()

    def can_start(self, card: Card) -> bool:
        spec = card_type_for(
            card.inject_prompt,
            getattr(self._adapter, "config_dir", None),
            review_playbook=self._settings.review.playbook,
        )
        return not spec.tools and self._adapter.live and _inspect() is not None

    def start(
        self,
        card: Card,
        *,
        cwd: str,
        prompt: str,
        resume: bool,
        report_path: Path,
        cancel: threading.Event,
        on_pid: Callable[[int], None],
    ) -> WorkerRunResult:
        argv = self._adapter.session_command(card, prompt=prompt, resume=resume, report_path=report_path)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lifecycle:
            if cancel.is_set():
                return self._failed(cwd, 1, "stopped before the session started")
            # A session left from an earlier attempt still owns the card's session name.
            self._close(card.id)
            block_id = self._new_session(card, cwd=cwd, argv=argv, parent_id=card.parent_id)
        return self._await_turn(card.id, block_id, cwd=cwd, report_path=report_path, cancel=cancel)

    def _live_parent_session(self, parent_id: str) -> str | None:
        blocks = _list_blocks()
        if blocks is None:
            return None
        return next(
            (b.session for b in blocks if b.exit_status is None and _session_matches_card(b.session, parent_id)),
            None,
        )

    def _new_session(self, card: Card, *, cwd: str, argv: list[str], parent_id: str | None = None) -> int:
        if parent_id is not None:
            parent_session = self._live_parent_session(parent_id)
            if parent_session is not None:
                proc = _tern(
                    "new", "tab", parent_session,
                    "--cwd", cwd, "--keep-open", "--json", "--", *argv,
                )
                if proc is not None and proc.returncode == 0:
                    block_id = int(json.loads(proc.stdout)["block"])
                    _invalidate_tern_inspect_cache()
                    with self._lock:
                        self._blocks[card.id] = block_id
                    return block_id

        name = _session_name(card)
        proc = _tern("new", "session", name, "--cwd", cwd, "--keep-open", "--json", "--", *argv)
        if proc is None or proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip() if proc is not None else "tern CLI unavailable"
            raise RuntimeError(f"tern could not open a session: {detail}")
        block_id = int(json.loads(proc.stdout)["block"])
        _invalidate_tern_inspect_cache()
        with self._lock:
            self._blocks[card.id] = block_id
            self._session_names[card.id] = name
        return block_id

    def _failed(self, cwd: str, exit_code: int, reason: str) -> WorkerRunResult:
        return self._adapter.turn_result(cwd=cwd, exit_code=exit_code, stdout="", stderr=reason)

    def _read_report(self, cwd: str, report_path: Path) -> WorkerRunResult | None:
        if not report_path.exists():
            return None
        report = json.loads(report_path.read_text(encoding="utf-8"))
        report_path.unlink()
        return self._adapter.turn_result(
            cwd=cwd,
            exit_code=1 if report["stop_reason"] == "error" else 0,
            stdout=str(report["text"]),
            stderr=str(report["error"]),
        )

    def _await_turn(
        self, card_id: str, block_id: int, *, cwd: str, report_path: Path, cancel: threading.Event
    ) -> WorkerRunResult:
        unreachable_since: float | None = None
        while not cancel.wait(self._settings.session_poll_seconds):
            # List before reading: a worker that reports and then exits must not look lost.
            blocks = _list_blocks()
            result = self._read_report(cwd, report_path)
            if result is not None:
                return result
            if blocks is None:
                now = time.monotonic()
                unreachable_since = unreachable_since or now
                if now - unreachable_since >= self._settings.tern_unreachable_grace_seconds:
                    return self._failed(cwd, 1, "Tern became unreachable before the worker finished a turn")
                continue
            unreachable_since = None
            block = next((b for b in blocks if b.id == block_id), None)
            if block is None:
                return self._failed(cwd, 1, "Tern session was closed before the worker finished a turn")
            if block.exit_status is not None:
                return self._failed(
                    cwd,
                    block.exit_status or 1,
                    f"worker exited (status {block.exit_status}) before finishing a turn",
                )
        return self._failed(cwd, 1, "stopped")

    def _card_blocks(self, card_id: str, blocks: list[_Block]) -> list[_Block]:
        """Blocks of this card's session, including the tracked one if the human moved or renamed it."""
        with self._lock:
            tracked = self._blocks.get(card_id)
        return [b for b in blocks if b.id == tracked or _session_matches_card(b.session, card_id)]

    def _live_block(self, card_id: str, blocks: list[_Block]) -> _Block | None:
        live = [b for b in self._card_blocks(card_id, blocks) if b.exit_status is None]
        with self._lock:
            tracked = self._blocks.get(card_id)
        # The worker's own block wins over shells the human split beside it.
        return next((b for b in live if b.id == tracked), live[0] if live else None)

    def has_live_session(self, card_id: str) -> bool:
        blocks = _list_blocks()
        return blocks is not None and self._live_block(card_id, blocks) is not None

    def focus(self, card: Card, *, cwd: str) -> dict[str, str] | None:
        blocks = _list_blocks()
        if blocks is None:
            return None
        argv = self._adapter.build_takeover_command(card)
        command = shell_command(argv, cwd=cwd)
        block = self._live_block(card.id, blocks)
        if block is not None:
            with self._lock:
                tracked_name = self._session_names.get(card.id)
            name = block.session or tracked_name or _session_name(card)
            if _tern_in_any_window("focus", str(block.id)):
                return {"mode": "tern_focused", "session": name, "command": command}
            detail = "the worker is still running, but Tern could not focus its block"
            return {"mode": "tern_live", "session": name, "command": command, "detail": detail}
        self.stop(card.id)
        try:
            block_id = self._new_session(card, cwd=cwd, argv=argv)
        except RuntimeError as exc:
            return {"mode": "command_only", "command": command, "detail": str(exc)}
        _tern("focus", str(block_id))
        return {"mode": "tern_opened", "session": _session_name(card), "command": command}

    def stop(self, card_id: str) -> bool:
        with self._lifecycle:
            return self._close(card_id)

    def _close(self, card_id: str) -> bool:
        blocks = _list_blocks()
        if blocks is None:
            return False
        # A retitled card or an earlier release may have left sessions under other names.
        names = {b.session for b in blocks if _session_matches_card(b.session, card_id)}
        with self._lock:
            tracked = self._blocks.pop(card_id, None)
            self._session_names.pop(card_id, None)
        stopped = False
        for name in sorted(names):
            stopped = _tern_in_any_window("kill", "session", name) or stopped
        # The human may have moved the worker's block out of its session or window.
        if any(b.id == tracked and b.session not in names for b in blocks):
            stopped = _tern_in_any_window("close", str(tracked)) or stopped
        _invalidate_tern_inspect_cache()
        return stopped


def default_backends(adapter: HarnessAdapter, settings: RuntimeSettings) -> list[SessionBackend]:
    """Backends in order of preference; the headless subprocess is always the last resort."""
    headless = SubprocessBackend(adapter, settings)
    if settings.session_backend == "subprocess" or not isinstance(adapter, InteractiveHarnessAdapter):
        return [headless]
    return [TernSessionBackend(adapter, settings), headless]
