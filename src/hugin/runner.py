"""Background WorkerRunner with pluggable workspaces, full log persistence, Block/Resume, and Tern Takeover."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

from hugin.adapters import HarnessAdapter, build_attempt_handoff
from hugin.config import RuntimeSettings, load_prompt_text, load_settings
from hugin.models import AttemptHandoff, Card, CardStatus, TrustLevel
from hugin.store import BoardStore
from hugin.workspaces import OvnfsManager, WorkspaceManager

DEFAULT_LOGS_DIR = Path.home() / ".local" / "share" / "hugin" / "logs"
TERN_CLI_TIMEOUT_SECONDS = 10.0
TAKEOVER_BLOCK_REASON = "Taken over in an interactive session; unblock to hand it back to the headless worker."


def _tern_session_name(card_id: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in card_id.lower())
    return f"hugin-{safe}"


def _open_in_tern(*, card_id: str, argv: list[str], cwd: Path) -> dict[str, str]:
    """Open or focus a Tern session running the interactive resume `argv` in the card's workspace."""
    resume_cmd = f"cd {shlex.quote(str(cwd))} && {shlex.join(argv)}"
    if shutil.which("tern") is None:
        return {"mode": "command_only", "command": resume_cmd, "detail": "tern CLI not found on PATH"}

    sname = _tern_session_name(card_id)
    ls_proc = subprocess.run(
        ["tern", "ls", "--json"],
        text=True,
        capture_output=True,
        timeout=TERN_CLI_TIMEOUT_SECONDS,
        check=False,
    )
    exists = False
    if ls_proc.returncode == 0 and ls_proc.stdout.strip():
        try:
            data = json.loads(ls_proc.stdout)
            if isinstance(data, list):
                exists = any(str(item.get("name", "")) == sname for item in data if isinstance(item, dict))
            elif isinstance(data, dict):
                sessions = data.get("sessions", [])
                exists = any(str(item.get("name", "")) == sname for item in sessions if isinstance(item, dict))
        except json.JSONDecodeError:
            exists = False

    if exists:
        subprocess.run(
            ["tern", "focus", sname],
            text=True,
            capture_output=True,
            timeout=TERN_CLI_TIMEOUT_SECONDS,
            check=False,
        )
        return {"mode": "tern_focused", "session": sname, "command": resume_cmd}

    create = subprocess.run(
        [
            "tern",
            "new",
            "session",
            sname,
            "--cwd",
            str(cwd),
            "--keep-open",
            "--",
            *argv,
        ],
        text=True,
        capture_output=True,
        timeout=TERN_CLI_TIMEOUT_SECONDS,
        check=False,
    )
    if create.returncode == 0:
        subprocess.run(
            ["tern", "focus", sname],
            text=True,
            capture_output=True,
            timeout=TERN_CLI_TIMEOUT_SECONDS,
            check=False,
        )
        return {"mode": "tern_opened", "session": sname, "command": resume_cmd}
    return {
        "mode": "command_only",
        "command": resume_cmd,
        "detail": (create.stderr or create.stdout).strip(),
    }


class WorkerRunner:
    """Runs headless workers asynchronously, persists full outputs, and manages Block/Resume/Takeover."""

    def __init__(
        self,
        *,
        store: BoardStore,
        adapter: HarnessAdapter,
        workspace_dir: Path,
        config_dir: Path | None = None,
        ovnfs: OvnfsManager | None = None,
        workspaces: WorkspaceManager | None = None,
        logs_dir: Path | None = None,
        settings: RuntimeSettings | None = None,
        on_update: Callable[[str | None], None] | None = None,
    ) -> None:
        self.store = store
        self.adapter = adapter
        self.workspace_dir = workspace_dir
        self.config_dir = config_dir
        self.settings = settings or load_settings(config_dir)
        self.ovnfs = ovnfs or OvnfsManager()
        self.workspaces = workspaces or WorkspaceManager(config_dir=config_dir, ovnfs=self.ovnfs)
        self.logs_dir = logs_dir or DEFAULT_LOGS_DIR
        self.on_update = on_update
        self._lock = threading.Lock()
        self._active_threads: dict[str, threading.Thread] = {}
        self._active_procs: dict[str, subprocess.Popen[str]] = {}
        # One flag per live worker thread; setting it voids the run before, during and after its process.
        self._cancel_flags: dict[str, threading.Event] = {}

    def _notify(self, toast: str | None) -> None:
        if self.on_update is not None:
            self.on_update(toast)

    def _card_base_dir(self, card: Card) -> Path:
        if card.workspace_dir.strip():
            return Path(card.workspace_dir).expanduser()
        return self.workspace_dir

    def _persist_logs(self, card_id: str, attempt_id: str, stdout_text: str, stderr_text: str) -> tuple[str, str]:
        card_log_dir = self.logs_dir / card_id
        card_log_dir.mkdir(parents=True, exist_ok=True)
        out_path = card_log_dir / f"{attempt_id}.md"
        err_path = card_log_dir / f"{attempt_id}.err"
        out_path.write_text(stdout_text, encoding="utf-8")
        if stderr_text:
            err_path.write_text(stderr_text, encoding="utf-8")
        return str(out_path), (str(err_path) if stderr_text else "")

    def _build_prompt(
        self,
        card: Card,
        *,
        handoff: AttemptHandoff | None,
        provider: str,
        cwd: Path,
        resume_note: str = "",
    ) -> str:
        if resume_note.strip():
            return f"# Human Unblock Input ({card.id})\n{resume_note.strip()}"
        parts: list[str] = []
        soft_prompt = load_prompt_text(card.inject_prompt, self.config_dir)
        if soft_prompt:
            parts.append(soft_prompt)
        merge_policy = (
            "EPHEMERAL (never merged back to main repo; focus on findings/report)"
            if card.isolation == "ovnfs_ephemeral"
            else "MERGEABLE (changes may be reviewed and merged)"
        )
        parts.append(
            f"# Runtime Environment\n- Workspace provider: `{provider}`\n- Working directory: `{cwd}`\n- Policy: {merge_policy}"
        )
        task_block = f"# Task ({card.id})\n{card.title}"
        if card.description.strip():
            task_block += f"\n\n{card.description.strip()}"
        parts.append(task_block)
        human_notes = [
            e.text
            for e in self.store.list_timeline(card.id)
            if e.trust == TrustLevel.HIGH and e.kind == "human"
        ]
        if human_notes:
            limit = self.settings.human_notes_context_limit
            parts.append("# Human High-Trust Constraints\n" + "\n".join(f"- {n}" for n in human_notes[-limit:]))
        if handoff is not None:
            parts.append(handoff.render_prompt())
        return "\n\n".join(parts)

    def stop_worker(self, card_id: str) -> bool:
        """Cancel the card's in-flight run and stop its headless process group, if one is running."""
        with self._lock:
            proc = self._cancel_run_locked(card_id)
        return self._terminate(proc)

    def _cancel_run_locked(self, card_id: str) -> subprocess.Popen[str] | None:
        """Void the card's in-flight run (caller holds `_lock`) and return its process, if spawned."""
        cancelled = self._cancel_flags.get(card_id)
        if cancelled is not None:
            cancelled.set()
        return self._active_procs.get(card_id)

    def _stop_after(self, card_id: str, transition: Callable[[], Card]) -> Card:
        """Apply a human status change before signalling the worker, so no scheduler tick can restart it."""
        with self._lock:
            card = transition()
            proc = self._cancel_run_locked(card_id)
        self._terminate(proc)
        return card

    def _terminate(self, proc: subprocess.Popen[str] | None) -> bool:
        """Gracefully stop a worker process group (SIGTERM -> SIGKILL)."""
        if proc is None or proc.poll() is not None:
            return False
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except ProcessLookupError:
            return False
        try:
            proc.wait(timeout=self.settings.graceful_stop_seconds)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
        return True

    def dispatch(
        self,
        card_id: str,
        *,
        reset_ovnfs: bool = False,
        handoff: AttemptHandoff | None = None,
        resume: bool = False,
        resume_note: str = "",
    ) -> bool:
        """Start a worker thread for a Running card; returns False when nothing was started."""
        with self._lock:
            existing = self._active_threads.get(card_id)
            if existing is not None and existing.is_alive():
                return False
            # Read under the lock: a hold applied after the caller last looked must win.
            card = self.store.get_card(card_id)
            if card is None or card.status != CardStatus.RUNNING:
                return False
            cancelled = threading.Event()
            t = threading.Thread(
                target=self._run_worker,
                args=(card_id, cancelled, reset_ovnfs, handoff, resume, resume_note),
                daemon=True,
                name=f"hugin-worker-{card_id}",
            )
            self._active_threads[card_id] = t
            self._cancel_flags[card_id] = cancelled
            t.start()
            return True

    def wait_for(self, card_id: str, timeout: float = 30.0) -> None:
        with self._lock:
            t = self._active_threads.get(card_id)
        if t is not None:
            t.join(timeout=timeout)

    def _run_worker(
        self,
        card_id: str,
        cancelled: threading.Event,
        reset_ovnfs: bool,
        handoff: AttemptHandoff | None,
        resume: bool,
        resume_note: str,
    ) -> None:
        attempt_id: str | None = None
        try:
            card = self.store.get_card(card_id)
            if card is None or cancelled.is_set():
                return
            base_dir = self._card_base_dir(card)
            if self.adapter.name == "mock":
                cwd = base_dir
                provider = "mock"
                fallback_note = ""
            else:
                resolved = self.workspaces.ensure_workspace(
                    base_dir=base_dir,
                    card_id=card_id,
                    isolation=card.isolation,
                    reset=reset_ovnfs,
                )
                cwd = resolved.path
                provider = resolved.provider
                fallback_note = resolved.fallback_note

            self.store.set_active_workspace(card_id, checkout_path=str(cwd), provider=provider)
            prompt = self._build_prompt(
                card,
                handoff=handoff,
                provider=provider,
                cwd=cwd,
                resume_note=resume_note if resume else "",
            )
            start_msg = f"Started {'resumed ' if resume else ''}headless turn (preset={card.preset}, provider={provider}, cwd={cwd})."
            if fallback_note:
                start_msg += f" [Fallback: {fallback_note}]"
            with self._lock:
                # Atomic with every hold: once cancelled, no new turn may be recorded as started.
                if cancelled.is_set():
                    return
                attempt_id = self.store.start_worker_run(
                    card_id=card_id,
                    preset=card.preset,
                    inject_prompt=card.inject_prompt,
                    isolation=card.isolation,
                    provider=provider,
                )
                self.store.append_timeline(
                    card_id,
                    kind="ai",
                    actor=f"{self.adapter.name} Worker",
                    text=start_msg,
                    trust=TrustLevel.MEDIUM,
                )
            self._notify(f"{card_id} worker started ({card.preset} · {provider})")

            def _on_spawn(proc: subprocess.Popen[str]) -> None:
                with self._lock:
                    self._active_procs[card_id] = proc
                    held = cancelled.is_set()
                if attempt_id is not None:
                    self.store.update_worker_run_pid(attempt_id, proc.pid)
                if held:  # the hold landed between the turn start and the spawn
                    self._terminate(proc)

            res = self.adapter.run_card(card, cwd=str(cwd), prompt=prompt, resume=resume, on_spawn=_on_spawn)
            out_path, err_path = self._persist_logs(card_id, attempt_id, res.full_stdout, res.full_stderr)

            # Checked and applied atomically so a late result never overwrites a stop or a human hold.
            with self._lock:
                if cancelled.is_set():
                    self.store.finish_worker_run(
                        attempt_id,
                        exit_code=res.exit_code,
                        outcome="stopped",
                        output_path=out_path,
                        stderr_path=err_path,
                    )
                    return
                if res.exit_code == 0:
                    ephemeral = card.isolation == "ovnfs_ephemeral"
                    reviewed = self.store.mark_needs_review(
                        card_id=card_id,
                        commit_sha="ephemeral-no-merge" if ephemeral else res.commit_sha,
                        test_cmd=res.test_cmd,
                        summary=res.summary,
                        output_path=out_path,
                        diff_stat="" if ephemeral else res.diff_stat,
                    )
                    if reviewed.awaiting_decision:
                        outcome, toast = "awaiting_decision", f"{card_id} needs your decision"
                    else:
                        outcome, toast = "needs_review", f"{card_id} ready for review"
                else:
                    self.store.record_attempt_failure(
                        card_id,
                        exit_code=res.exit_code,
                        stderr_tail=res.stderr_tail or res.summary,
                        diff_stat=res.diff_stat,
                        output_path=out_path,
                        mark_failed=True,
                    )
                    outcome, toast = "failed", f"{card_id} failed (exit={res.exit_code}); ready for Respawn"
                self.store.finish_worker_run(
                    attempt_id,
                    exit_code=res.exit_code,
                    outcome=outcome,
                    output_path=out_path,
                    stderr_path=err_path,
                )
            self._notify(toast)
        except Exception as exc:
            with self._lock:
                held = cancelled.is_set()
                if not held:
                    self.store.record_attempt_failure(card_id, exit_code=1, stderr_tail=str(exc), mark_failed=True)
                if attempt_id is not None:
                    self.store.finish_worker_run(attempt_id, exit_code=1, outcome="stopped" if held else "error")
            if not held:
                self._notify(f"{card_id} worker error: {exc}")
        finally:
            with self._lock:
                self._active_procs.pop(card_id, None)
                self._cancel_flags.pop(card_id, None)
                self._active_threads.pop(card_id, None)

    def cleanup_ephemeral_if_needed(self, card: Card) -> None:
        """Remove ephemeral virtual workspace ONLY after the human marks the card Done or Rejected."""
        if card.isolation != "ovnfs_ephemeral" or not card.active_provider or card.active_provider in ("mock", "direct"):
            return
        self.workspaces.remove_workspace(
            base_dir=self._card_base_dir(card),
            card_id=card.id,
            provider=card.active_provider,
        )
        self.store.set_active_workspace(card.id, checkout_path="", provider="")

    def complete_card(self, card_id: str, *, note: str = "") -> Card:
        """Human accepts card as Done (1-click from Needs Review or Force Done) and cleans ephemeral workspace."""
        card = self._stop_after(card_id, lambda: self.store.force_done(card_id, note=note))
        self.cleanup_ephemeral_if_needed(card)
        return card

    def reject_card(self, card_id: str, *, comment: str = "") -> Card:
        card = self._stop_after(card_id, lambda: self.store.reject_card(card_id, comment=comment))
        self.cleanup_ephemeral_if_needed(card)
        return card

    def block_card(self, card_id: str, *, reason: str) -> Card:
        """Move card into Blocked with reason and stop its headless worker."""
        return self._stop_after(card_id, lambda: self.store.block_card(card_id, reason=reason))

    def unblock_card(self, card_id: str, *, note: str) -> Card:
        """Unblock a Blocked card with human input and resume its omp session."""
        # A worker that asked for a decision may still be finishing its turn.
        self.stop_worker(card_id)
        self.wait_for(card_id)
        card = self.store.unblock_card(card_id, note=note)
        self.dispatch(card_id, reset_ovnfs=False, resume=True, resume_note=note)
        return card

    def takeover_card(self, card_id: str) -> dict[str, str]:
        """Hold the card, stop its headless worker, and open its session for the human in Tern."""

        def _hold() -> Card:
            card = self.store.get_card(card_id)
            if card is None:
                raise ValueError(f"card {card_id} not found")
            # Only Running cards are dispatched. A Blocked card without a reason is still auto-unlocked
            # by its dependency, so it needs one too. Other states never restart on their own.
            if card.status == CardStatus.RUNNING or (card.status == CardStatus.BLOCKED and not card.blocked_reason):
                return self.store.block_card(card_id, reason=TAKEOVER_BLOCK_REASON)
            return card

        card = self._stop_after(card_id, _hold)
        cwd = Path(card.active_checkout_path) if card.active_checkout_path else self._card_base_dir(card)
        res = _open_in_tern(card_id=card.id, argv=self.adapter.build_takeover_command(card), cwd=cwd)
        self.store.append_timeline(
            card_id,
            kind="human",
            actor="You (Takeover)",
            text=f"Takeover ({res['mode']}): {res['command']}",
            trust=TrustLevel.HIGH,
        )
        return res

    def respawn(
        self,
        card_id: str,
        *,
        new_preset: str | None = None,
        reset_ovnfs: bool = False,
        note: str = "",
    ) -> AttemptHandoff:
        self.stop_worker(card_id)
        card = self.store.get_card(card_id)
        if card is not None and reset_ovnfs and card.active_provider and self.adapter.name != "mock":
            prev_diff = self.workspaces.diff_stat(
                base_dir=self._card_base_dir(card),
                card_id=card_id,
                provider=card.active_provider,
            )
            if prev_diff:
                self.store.record_attempt_failure(
                    card_id,
                    exit_code=1,
                    stderr_tail="Reset requested by human",
                    diff_stat=prev_diff,
                    mark_failed=False,
                )
        handoff = build_attempt_handoff(
            self.store,
            card_id=card_id,
            new_preset=new_preset,
            reset_ovnfs=reset_ovnfs,
            human_note=note,
        )
        self.store.respawn_card(
            card_id=card_id, new_preset=new_preset, reset_ovnfs=reset_ovnfs, handoff=handoff
        )
        self.dispatch(card_id, reset_ovnfs=reset_ovnfs, handoff=handoff)
        return handoff

    def dispatch_unclaimed_running_cards(self) -> int:
        """Pick up cards set to running externally (e.g. via MCP or dependency unlock)."""
        return sum(
            self.dispatch(card.id)
            for card in self.store.list_cards(include_archived=False)
            if card.status == CardStatus.RUNNING
        )
