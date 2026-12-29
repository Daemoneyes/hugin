"""Background WorkerRunner with pluggable workspaces, full log persistence, Block/Resume, and Takeover."""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from hugin.adapters import (
    HarnessAdapter,
    WorkerRunResult,
    build_attempt_handoff,
    classify_provider_error,
)
from hugin.config import RuntimeSettings, load_prompt_text, load_settings
from hugin.merge import (
    ConflictHandoff,
    MergeQueue,
    escalation_question,
    next_preset,
    resolution_prompt,
    reviewed_head_drift,
)
from hugin.models import (
    MERGE_RESOLVE_ATTEMPTS,
    MERGE_STATUSES,
    UPSTREAM_SLICE_SUMMARY_CHARS,
    UPSTREAM_SLICE_TOTAL_CHARS,
    WORKER_STATUSES,
    AttemptHandoff,
    Card,
    CardStatus,
    MergeConflict,
    TrustLevel,
)
from hugin.notifications import notify_human
from hugin.review import GateResult, ReviewGate, fix_prompt, git_patch
from hugin.sessions import SessionBackend, default_backends, shell_command
from hugin.store import BoardStore
from hugin.workspaces import OvnfsManager, WorkspaceManager

# Boilerplate human timeline actors excluded from parent high-trust constraints slice.
_BOILERPLATE_ACTORS = frozenset({"You (Approve)", "You (Merge & Done)", "You (Force Done)"})

DEFAULT_LOGS_DIR = Path.home() / ".local" / "share" / "hugin" / "logs"
TAKEOVER_BLOCK_REASON = "Taken over in an interactive session; unblock to hand it back to a worker."
TRANSIENT_BACKOFF_SECONDS = (60.0, 120.0, 240.0)


@dataclass(frozen=True, slots=True)
class _GatedTurn:
    result: GateResult
    # The worker had already recorded its evidence and moved the card to Needs Review.
    held: bool
    retry: bool
    summary: str


class WorkerRunner:
    """Runs workers asynchronously, persists full outputs, and manages Block/Resume/Takeover."""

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
        backends: Sequence[SessionBackend] | None = None,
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
        self.backends = list(backends) if backends is not None else default_backends(adapter, self.settings)
        self.gate = ReviewGate(adapter, self.settings, config_dir)
        self._lock = threading.Lock()
        # One thread and cancel flag per run; setting the flag voids the run at any stage.
        self._active_runs: dict[str, tuple[threading.Thread, threading.Event]] = {}
        self._cancel_reasons: dict[str, str] = {}
        self._merges = MergeQueue(self._process_merge)

    def _notify(self, toast: str | None) -> None:
        if self.on_update is not None:
            self.on_update(toast)

    def _notify_human(self, card: Card) -> None:
        notify_human(self.settings.notify_cmd, card)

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
        if card.status == CardStatus.RESOLVING_CONFLICT:
            return self._conflict_prompt(card, checkout=cwd, decision=resume_note)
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
            if e.trust == TrustLevel.HIGH and e.kind == "human" and e.actor not in _BOILERPLATE_ACTORS
        ]
        if human_notes:
            limit = self.settings.human_notes_context_limit
            parts.append("# Human High-Trust Constraints\n" + "\n".join(f"- {n}" for n in human_notes[-limit:]))
        # Layer 1: Parent high-trust constraints (downward).
        if card.parent_id:
            parent = self.store.get_card(card.parent_id)
            if parent is not None:
                p_notes = [
                    e.text
                    for e in self.store.list_timeline(parent.id)
                    if e.trust == TrustLevel.HIGH and e.kind == "human" and e.actor not in _BOILERPLATE_ACTORS
                ]
                parent_lines = [f"# Parent Context ({parent.id})\n- Title: {parent.title}"]
                if p_notes:
                    limit = self.settings.human_notes_context_limit
                    parent_lines.append("- Human high-trust constraints:")
                    parent_lines.extend(f"  * {n}" for n in p_notes[-limit:])
                parts.append("\n".join(parent_lines))
        # Layer 2: Bounded 1-hop upstream dependency slice (medium-trust reference data).
        if card.depends_on_ids:
            dep_lines = [
                "# Upstream Context (medium-trust, worker-reported data; verify before relying)"
            ]
            total = 0
            for dep_id in card.depends_on_ids:
                dep = self.store.get_card(dep_id)
                if dep is None:
                    continue
                summary = (dep.evidence.summary if dep.evidence else "")[:UPSTREAM_SLICE_SUMMARY_CHARS]
                chunk = [f"- {dep.id} ({dep.status.value}): {dep.title}"]
                if summary:
                    chunk.append(f"  summary: {summary}")
                if dep.decisions:
                    dec_txt = "; ".join(f"[{d.category}] {d.choice}" for d in dep.decisions[:5])
                    chunk.append(f"  decisions: {dec_txt[:UPSTREAM_SLICE_SUMMARY_CHARS]}")
                if dep.last_output_path:
                    chunk.append(f"  report: {dep.last_output_path}")
                block = "\n".join(chunk)
                if total + len(block) > UPSTREAM_SLICE_TOTAL_CHARS:
                    dep_lines.append("- ... [upstream slice truncated]")
                    break
                dep_lines.append(block)
                total += len(block)
            parts.append("\n".join(dep_lines))
        # Layer 3: Thin sibling coordinates (awareness only; no transcripts or conclusions).
        siblings = self.store.list_siblings(card.id)
        if siblings:
            sib_lines = ["# Sibling Cards (coordinates only)"]
            for sib in siblings[:10]:
                sib_lines.append(f"- {sib.id} ({sib.status.value}): {sib.title}")
            parts.append("\n".join(sib_lines))
        if handoff is not None:
            parts.append(handoff.render_prompt())
        return "\n\n".join(parts)

    def _conflict_prompt(self, card: Card, *, checkout: Path, decision: str) -> str:
        base_dir = self._card_base_dir(card)
        prompt = resolution_prompt(card, checkout=checkout, base_dir=base_dir, decision=decision)
        if card.merge_attempt < MERGE_RESOLVE_ATTEMPTS:
            return prompt
        runs = self.store.list_worker_runs(card.id)
        brief = ConflictHandoff(
            card=card,
            others=self._other_cards(card),
            old_preset=str(runs[-1]["preset"]) if runs else card.preset,
            logs_dir=self.logs_dir,
        )
        return f"{prompt}\n\n{brief.render_prompt()}"

    def _other_cards(self, card: Card) -> list[Card]:
        """Cards whose merges put the conflicting content into the main folder."""
        ids = self.store.merged_by(
            str(self._card_base_dir(card).resolve()), [c.path for c in card.merge_conflicts]
        )
        return [other for cid in ids if cid != card.id and (other := self.store.get_card(cid)) is not None]

    def is_mergeable(self, card: Card) -> bool:
        """Whether the card holds changes in a checkout the Merge Queue can apply."""
        return (
            card.status == CardStatus.NEEDS_REVIEW
            and card.isolation == "ovnfs_mergeable"
            and bool(card.active_checkout_path)
            and self.workspaces.ovnfs_for(card.active_provider) is not None
        )

    def merge_card(self, card_id: str) -> Card:
        """Human "Merge & Done": queue the card's changes for its main folder."""
        card = self.store.get_card(card_id)
        if card is None:
            raise ValueError(f"card {card_id} not found")
        if card.status == CardStatus.DONE:
            self._end_sessions(card_id)
            if card.active_checkout_path:
                self.store.clear_active_workspace(card_id)
            return self.store.get_card(card_id) or card
        ovnfs = self.workspaces.ovnfs_for(card.active_provider)
        if not self.is_mergeable(card) or ovnfs is None:
            raise ValueError(f"card {card_id} has no ovnfs checkout to merge; use Done")
        if drift := self._head_drift(card, ovnfs):
            raise ValueError(f"card {card_id}: {drift}")
        card = self._stop_after(card_id, lambda: self.store.begin_merge(card_id))
        self._enqueue_merge(card)
        return card

    def _head_drift(self, card: Card, ovnfs: OvnfsManager) -> str:
        """The reviewed-SHA lock: non-empty when the checkout moved past the commit in the evidence."""
        if card.evidence is None:
            return ""
        return reviewed_head_drift(
            Path(card.active_checkout_path),
            card.evidence.commit_sha,
            partial(ovnfs.changed_paths, card.id, self._card_base_dir(card)),
        )

    def _enqueue_merge(self, card: Card) -> None:
        self._merges.put(str(self._card_base_dir(card).resolve()), card.id)

    def _process_merge(self, card_id: str) -> None:
        """Queue consumer: apply a Merging card, or start the next resolution turn of a failed one."""
        try:
            card = self.store.get_card(card_id)
            if card is None:
                return
            if card.status == CardStatus.DONE:
                self._end_sessions(card_id)
                if card.active_checkout_path:
                    self.store.clear_active_workspace(card_id)
                return
            if card.status not in MERGE_STATUSES:
                return
            ovnfs = self.workspaces.ovnfs_for(card.active_provider)
            if ovnfs is None:
                self.store.abort_merge(card_id, f"provider {card.active_provider!r} cannot merge")
            elif card.status == CardStatus.MERGING:
                self._apply_merge(card, ovnfs)
            else:
                self._resolve_conflict(card, ovnfs)
        except Exception as exc:
            self.store.abort_merge(card_id, str(exc))
            self._notify(f"{card_id} merge error: {exc}")

    def _apply_merge(self, card: Card, ovnfs: OvnfsManager) -> None:
        base_dir = self._card_base_dir(card)
        # Checked again here: the checkout can move while the card waits in the queue.
        if drift := self._head_drift(card, ovnfs):
            self.store.abort_merge(card.id, drift)
            self._notify(f"{card.id} not merged: checkout HEAD moved since review")
            return
        result = ovnfs.apply_checkout(card.id, base_dir)
        if result.ok:
            done = self.store.complete_merge(card.id, base_dir=str(base_dir.resolve()), paths=result.applied)
            if done.status == CardStatus.DONE:
                ovnfs.remove_checkout(card.id, base_dir)
                self.store.set_active_workspace(card.id, checkout_path="", provider="")
                self._notify(f"{card.id} merged and Done")
        elif result.conflicts:
            self._resolve_conflict(card, ovnfs, refused=result.conflicts)
        else:
            # The tool failed, not the merge: no resolution attempt is spent on it.
            self.store.abort_merge(card.id, f"ovnfs apply failed: {result.detail}")
            self._notify(f"{card.id} merge failed; see its timeline")

    def _resolve_conflict(
        self, card: Card, ovnfs: OvnfsManager, *, refused: Sequence[MergeConflict] = ()
    ) -> None:
        """Pull into the card's own checkout, then wake its worker or, out of attempts, ask the human."""
        base_dir = self._card_base_dir(card)
        pulled = ovnfs.pull_checkout(card.id, base_dir)
        if not pulled.ok and not pulled.conflicts:
            self.store.abort_merge(card.id, f"ovnfs pull failed: {pulled.detail}")
            return
        current = self.store.get_card(card.id)
        if current is None or current.status not in MERGE_STATUSES:
            return
        conflicts = [*refused, *pulled.conflicts]
        if refused or {c.path for c in conflicts} - {c.path for c in current.merge_conflicts}:
            reason = "Merge conflict with the main folder" if refused else current.last_stderr_tail
            self.store.record_merge_failure(card.id, reason, conflicts)
            current = self.store.get_card(card.id) or current
        attempt = current.merge_attempt + 1
        if attempt > MERGE_RESOLVE_ATTEMPTS:
            self.store.request_feedback(card.id, escalation_question(current, self._other_cards(current)))
            self._notify(f"{card.id} needs your decision")
            return
        preset = current.preset
        if attempt > 1:
            preset = next_preset(preset, self.settings.preset_escalation)
        resolution = self.store.begin_resolution(card.id, attempt=attempt, preset=preset)
        if resolution is not None:
            self._notify_human(resolution)
            self._notify(f"{card.id} resolving a merge conflict (attempt {attempt})")
            self.dispatch(card.id, resume=True)

    def _judge_resolution(self, card: Card, res: WorkerRunResult, unresolved: list[str]) -> bool:
        """Gate a finished resolution turn: clean exit, passing evidence, and no sticky decision ack hold."""
        evidence = card.evidence
        if res.exit_code == 0 and evidence is not None and evidence.exit_code == 0:
            if card.decision_ack_required:
                self.store.abort_merge(
                    card.id, "New decision requires human acknowledgment before merging"
                )
                return False
            self.store.requeue_merge(card.id)
            return True
        if res.exit_code != 0:
            reason = f"Resolution worker exited {res.exit_code}: {res.stderr_tail or res.summary}"
        elif evidence is not None:
            reason = f"Verify gates failed (exit={evidence.exit_code}): {evidence.summary}"
        else:
            reason = "Resolution turn ended without passing gate evidence."
        if unresolved:
            reason += f"\nStill conflicting: {', '.join(unresolved)}"
        self.store.record_merge_failure(card.id, reason)
        return False

    def stop_worker(self, card_id: str) -> bool:
        """Cancel the card's in-flight run and end its worker session."""
        with self._lock:
            self._cancel_run_locked(card_id)
        return self._end_sessions(card_id)

    def enforce_worker_timeouts(self) -> int:
        """Block running cards whose latest active worker run exceeded the wall-clock limit."""
        limit = self.settings.worker_timeout_seconds
        if limit <= 0:
            return 0

        timed_out = 0
        now = self.store.clock.now()
        for card in self.store.list_cards(include_archived=False):
            if card.status != CardStatus.RUNNING:
                continue
            active_runs = [
                run
                for run in self.store.list_worker_runs(card.id)
                if run["finished_at"] is None and str(run["outcome"]) == "running"
            ]
            if not active_runs:
                continue
            latest = max(active_runs, key=lambda run: float(run["started_at"]))
            elapsed = max(0.0, now - float(latest["started_at"]))
            if elapsed < limit:
                continue

            reason = (
                f"Worker circuit breaker timed out: elapsed={elapsed:.1f}s, "
                f"limit={limit:.1f}s"
            )
            with self._lock:
                current = self.store.get_card(card.id)
                if current is None or current.status != CardStatus.RUNNING:
                    continue
                blocked = self.store.block_card(card.id, reason=reason)
                self._notify_human(blocked)
                self._cancel_run_locked(card.id, reason="timed_out")
            stopped = self._end_sessions(card.id)
            if stopped:
                self._notify(f"{card.id} worker timed out and was stopped")
            timed_out += 1
        return timed_out

    def _cancel_run_locked(self, card_id: str, reason: str = "stopped") -> None:
        """Void the card's in-flight run (caller holds `_lock`)."""
        self._cancel_reasons[card_id] = reason
        run = self._active_runs.get(card_id)
        if run is not None:
            run[1].set()

    def _end_sessions(self, card_id: str) -> bool:
        stopped = [backend.stop(card_id) for backend in (*self.backends, self.gate.backend)]
        return any(stopped)

    def _stop_after(self, card_id: str, transition: Callable[[], Card]) -> Card:
        """Apply a human status change before signalling the worker, so no scheduler tick can restart it."""
        with self._lock:
            card = transition()
            self._cancel_run_locked(card_id)
        self._end_sessions(card_id)
        return card

    def dispatch(
        self,
        card_id: str,
        *,
        reset_ovnfs: bool = False,
        handoff: AttemptHandoff | None = None,
        resume: bool = False,
        resume_note: str = "",
    ) -> bool:
        """Start a worker thread for a card awaiting a turn; returns False when nothing was started."""
        with self._lock:
            return self._dispatch_locked(card_id, reset_ovnfs, handoff, resume, resume_note)

    def _dispatch_locked(
        self,
        card_id: str,
        reset_ovnfs: bool,
        handoff: AttemptHandoff | None,
        resume: bool,
        resume_note: str,
        fix: str = "",
    ) -> bool:
        existing = self._active_runs.get(card_id)
        # A cancelled run that is still winding down never blocks its replacement.
        if existing is not None and existing[0].is_alive() and not existing[1].is_set():
            return False
        # Read under the lock: a hold applied after the caller last looked must win.
        card = self.store.get_card(card_id)
        if card is None or card.status not in WORKER_STATUSES:
            return False
        cancel = threading.Event()
        t = threading.Thread(
            target=self._run_worker,
            args=(card_id, cancel, reset_ovnfs, handoff, resume, resume_note, fix),
            daemon=True,
            name=f"hugin-worker-{card_id}",
        )
        self._active_runs[card_id] = (t, cancel)
        t.start()
        return True

    def wait_for(self, card_id: str, timeout: float = 30.0) -> None:
        with self._lock:
            run = self._active_runs.get(card_id)
        if run is not None:
            run[0].join(timeout=timeout)

    def _run_worker(
        self,
        card_id: str,
        cancel: threading.Event,
        reset_ovnfs: bool,
        handoff: AttemptHandoff | None,
        resume: bool,
        resume_note: str,
        fix: str,
    ) -> None:
        attempt_id: str | None = None
        # Set when the turn leaves a merge for the queue to continue.
        follow_up: Card | None = None
        # Set when the review gate sends the findings back to the worker.
        next_fix = ""
        resolving = False
        try:
            card = self.store.get_card(card_id)
            if card is None or cancel.is_set():
                return
            base_dir = self._card_base_dir(card)
            resolving = card.status == CardStatus.RESOLVING_CONFLICT
            if resolving:
                # Conflicts were pulled into this checkout: never replace or fall back from it.
                if not Path(card.active_checkout_path).is_dir():
                    raise RuntimeError(f"checkout {card.active_checkout_path!r} is gone")
                cwd, provider, fallback_note = Path(card.active_checkout_path), card.active_provider, ""
                resume = True
            elif self.adapter.name == "mock":
                cwd = base_dir
                provider = "mock"
                fallback_note = ""
            else:
                resolved = self.workspaces.ensure_workspace(
                    base_dir=base_dir,
                    card_id=card_id,
                    isolation=card.isolation,
                    reset=reset_ovnfs,
                    require_isolated=card.origin == "agent_derived" and card.isolation == "ovnfs_ephemeral",
                )
                cwd = resolved.path
                provider = resolved.provider
                fallback_note = resolved.fallback_note

            backend = next(b for b in self.backends if b.can_start())
            self.store.set_active_workspace(card_id, checkout_path=str(cwd), provider=provider)
            prompt = fix or self._build_prompt(
                card,
                handoff=handoff,
                provider=provider,
                cwd=cwd,
                resume_note=resume_note if resume else "",
            )
            start_msg = f"Started {'resumed ' if resume else ''}{backend.name} turn (preset={card.preset}, provider={provider}, cwd={cwd})."
            if fallback_note:
                start_msg += f" [Fallback: {fallback_note}]"
            with self._lock:
                # Atomic with every hold: once cancelled, no new turn may be recorded as started.
                if cancel.is_set():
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

            res: WorkerRunResult | None = None
            retry_count = 0
            while True:
                try:
                    res = backend.start(
                        card,
                        cwd=str(cwd),
                        prompt=prompt,
                        resume=resume,
                        report_path=self.logs_dir / card_id / f"{attempt_id}.turn.json",
                        cancel=cancel,
                        on_pid=partial(self.store.update_worker_run_pid, attempt_id),
                    )
                    if res.provider_error.kind == "unknown":
                        provider_error = classify_provider_error(
                            f"{res.summary}\n{res.full_stdout}\n{res.full_stderr}\n{res.stderr_tail}"
                        )
                        if provider_error.kind != "unknown":
                            res.provider_error = provider_error
                except Exception as exc:
                    provider_error = classify_provider_error(str(exc))
                    res = WorkerRunResult(
                        exit_code=1,
                        commit_sha="non-git",
                        test_cmd="omp -p --wait-async",
                        summary=str(exc),
                        stderr_tail=str(exc),
                        full_stdout="",
                        full_stderr=str(exc),
                        provider_error=provider_error,
                    )

                if not res.provider_error.retryable or retry_count >= len(TRANSIENT_BACKOFF_SECONDS):
                    break

                delay = TRANSIENT_BACKOFF_SECONDS[retry_count]
                retry_count += 1
                with self._lock:
                    self.store.append_timeline(
                        card_id,
                        kind="ai",
                        actor=f"{self.adapter.name} Worker",
                        text=(
                            f"Transient provider error ({res.provider_error.code}); "
                            f"retry {retry_count}/{len(TRANSIENT_BACKOFF_SECONDS)} in {int(delay)}s"
                        ),
                        trust=TrustLevel.MEDIUM,
                    )
                if cancel.wait(delay):
                    return

            if res is None:
                return
            out_path, err_path = self._persist_logs(card_id, attempt_id, res.full_stdout, res.full_stderr)
            ovnfs = self.workspaces.ovnfs_for(provider) if resolving else None
            unresolved = ovnfs.list_conflict_files(cwd) if ovnfs else []
            gated = (
                self._gate_turn(
                    card_id,
                    cwd=cwd,
                    provider=provider,
                    log_prefix=self.logs_dir / card_id / attempt_id,
                    cancel=cancel,
                )
                if res.exit_code == 0 and not resolving
                else None
            )

            # Checked and applied atomically so a late result never overwrites a stop or a human hold.
            with self._lock:
                if cancel.is_set():
                    outcome = self._cancel_reasons.pop(card_id, "stopped")
                    self.store.finish_worker_run(
                        attempt_id,
                        exit_code=res.exit_code,
                        outcome=outcome,
                        output_path=out_path,
                        stderr_path=err_path,
                    )
                    return
                current = self.store.get_card(card_id) or card
                if current.status == CardStatus.RESOLVING_CONFLICT:
                    self.store.set_output_path(card_id, out_path)
                    follow_up = current
                    if self._judge_resolution(current, res, unresolved):
                        outcome, toast = "resolved", f"{card_id} conflict resolved; merging"
                    else:
                        outcome, toast = "resolution_failed", f"{card_id} conflict resolution failed"
                elif gated is not None and current.status == CardStatus.RUNNING:
                    self.store.set_output_path(card_id, out_path)
                    report = "\n\n".join(p for p in (gated.result.report, gated.summary) if p)
                    if gated.retry:
                        current = self.store.begin_review_round(card_id, report)
                        rounds = self.settings.review.rounds
                        next_fix = fix_prompt(current, report, rounds)
                        outcome = "review_fix"
                        toast = f"{card_id} review gate failed; fix round {current.review_round}/{rounds}"
                    else:
                        if not gated.held:
                            self.store.mark_needs_review(
                                card_id=card_id,
                                commit_sha=res.commit_sha,
                                test_cmd=res.test_cmd,
                                summary=res.summary,
                                output_path=out_path,
                                diff_stat=res.diff_stat,
                            )
                        settled = self.store.settle_review(
                            card_id,
                            report,
                            check_cmd=self.settings.review.check_cmd,
                            check_exit=gated.result.check_exit,
                        )
                        self._notify_human(settled)
                        outcome, toast = "needs_review", f"{card_id} review gate {gated.result.verdict}"
                elif current.status != CardStatus.RUNNING and not current.awaiting_decision:
                    # Settled during the turn (e.g. MCP evidence): that verdict stands.
                    self.store.set_output_path(card_id, out_path)
                    outcome = current.status.value
                    toast = f"{card_id} report saved ({outcome})"
                elif res.exit_code == 0:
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
                    self._notify_human(reviewed)
                else:
                    self.store.record_attempt_failure(
                        card_id,
                        exit_code=res.exit_code,
                        stderr_tail=res.stderr_tail or res.summary,
                        diff_stat=res.diff_stat,
                        output_path=out_path,
                        mark_failed=True,
                    )
                    failed = self.store.get_card(card_id)
                    if failed is not None:
                        self._notify_human(failed)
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
                held = cancel.is_set()
                if not held:
                    failed = self.store.get_card(card_id)
                    if resolving and failed is not None and failed.status == CardStatus.RESOLVING_CONFLICT:
                        self.store.record_merge_failure(card_id, f"Resolution worker error: {exc}")
                        follow_up = failed
                    else:
                        self.store.record_attempt_failure(card_id, exit_code=1, stderr_tail=str(exc), mark_failed=True)
                        failed = self.store.get_card(card_id)
                        if failed is not None:
                            self._notify_human(failed)
                if attempt_id is not None:
                    self.store.finish_worker_run(attempt_id, exit_code=1, outcome="stopped" if held else "error")
            if not held:
                self._notify(f"{card_id} worker error: {exc}")
        finally:
            with self._lock:
                run = self._active_runs.get(card_id)
                if run is not None and run[0] is threading.current_thread():
                    del self._active_runs[card_id]
                # Same critical section, so the scheduler cannot slip in a turn without the findings.
                if next_fix and not cancel.is_set():
                    self._dispatch_locked(card_id, False, None, True, "", next_fix)
            # Queued only now, so the next turn is not refused as a duplicate of this one.
            if follow_up is not None:
                self._enqueue_merge(follow_up)

    def _gate_turn(
        self,
        card_id: str,
        *,
        cwd: Path,
        provider: str,
        log_prefix: Path,
        cancel: threading.Event,
    ) -> _GatedTurn | None:
        """Run the configured review gate on a clean turn; None when it does not apply."""
        review = self.settings.review
        if not review.active:
            return None
        with self._lock:
            card = self.store.get_card(card_id)
            if cancel.is_set() or card is None or card.isolation == "ovnfs_ephemeral":
                return None
            held = card.status == CardStatus.NEEDS_REVIEW
            if held:
                # Not mergeable while it is being checked.
                card = self.store.hold_for_review_gate(card_id)
            elif card.status != CardStatus.RUNNING:
                return None
        base_dir = self._card_base_dir(card)
        ovnfs = self.workspaces.ovnfs_for(provider)
        patch = partial(ovnfs.diff_patch, card_id, base_dir) if ovnfs else partial(git_patch, cwd, base_dir)
        # The worker's turn succeeded: a broken gate goes to the human, not to a failed card.
        try:
            result = self.gate.evaluate(card, cwd=cwd, patch=patch, log_prefix=log_prefix, cancel=cancel)
        except Exception as exc:
            result = GateResult("inconclusive", f"Review gate error: {exc}")
        retry = result.verdict == "failed" and card.review_round < review.rounds
        summary = ""
        if not retry:
            try:
                summary = self.gate.summarize(card, cwd=cwd, patch=patch, log_prefix=log_prefix, cancel=cancel)
            except Exception as exc:
                summary = f"Summary pass failed: {exc}"
        return _GatedTurn(result=result, held=held, retry=retry, summary=summary)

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
        self._notify_human(card)
        self.cleanup_ephemeral_if_needed(card)
        return card

    def block_card(self, card_id: str, *, reason: str) -> Card:
        """Move card into Blocked with reason and stop its headless worker."""
        card = self._stop_after(card_id, lambda: self.store.block_card(card_id, reason=reason))
        self._notify_human(card)
        return card

    def unblock_card(self, card_id: str, *, note: str) -> Card:
        """Unblock a Blocked card with human input and resume its omp session."""
        # A worker that asked for a decision may still be finishing its turn.
        self.stop_worker(card_id)
        self.wait_for(card_id)
        card = self.store.unblock_card(card_id, note=note)
        self.dispatch(card_id, reset_ovnfs=False, resume=True, resume_note=note)
        return card

    def takeover_card(self, card_id: str) -> dict[str, str]:
        """Hand the card's harness session to the human.

        A live session is focused as it is and its turn report still lands. Otherwise the card is
        held in Blocked, its worker is stopped, and the harness session is reopened.
        """
        live = any(backend.has_live_session(card_id) for backend in self.backends)
        with self._lock:
            card = self.store.get_card(card_id)
            if card is None:
                raise ValueError(f"card {card_id} not found")
            run = self._active_runs.get(card_id)
            watched = run is not None and run[0].is_alive() and not run[1].is_set()
            # A card mid-turn also needs its watcher, or a second worker could be started.
            joined = live and (card.status not in WORKER_STATUSES or watched)
            # A Blocked card without a reason is still auto-unlocked by its dependency.
            unreasoned = card.status == CardStatus.BLOCKED and not card.blocked_reason
            unheld = card.status in (*WORKER_STATUSES, CardStatus.MERGING)
            if unreasoned or (unheld and not joined):
                card = self.store.block_card(card_id, reason=TAKEOVER_BLOCK_REASON)
                self._notify_human(card)
            if not joined:
                self._cancel_run_locked(card_id)
        if not joined:
            self._end_sessions(card_id)
        cwd = card.active_checkout_path or str(self._card_base_dir(card))
        res = next(
            (shown for backend in self.backends if (shown := backend.focus(card, cwd=cwd)) is not None),
            {"mode": "command_only", "command": shell_command(self.adapter.build_takeover_command(card), cwd=cwd)},
        )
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
        """Enforce per-run timeouts, then pick up cards set to running externally."""
        self.enforce_worker_timeouts()
        return sum(
            self.dispatch(card.id)
            for card in self.store.list_cards(include_archived=False)
            if card.status == CardStatus.RUNNING
        )
