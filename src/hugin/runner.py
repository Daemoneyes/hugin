"""Background WorkerRunner with pluggable workspaces, full log persistence, Review child-cards, and LifecycleDecider."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path

from hugin.adapters import (
    HarnessAdapter,
    WorkerRunResult,
    build_handoff_brief,
    classify_provider_error,
)
from hugin.config import RuntimeSettings, load_prompt_text, load_settings
from hugin.decision import DecisionClient, LifecycleDecider
from hugin.merge import (
    MergeQueue,
    build_conflict_handoff,
    escalation_question,
    next_preset,
    resolution_prompt,
    reviewed_head_drift,
)
from hugin.models import (
    CARD_ID_ENV,
    MERGE_RESOLVE_ATTEMPTS,
    MERGE_STATUSES,
    UPSTREAM_SLICE_SUMMARY_CHARS,
    UPSTREAM_SLICE_TOTAL_CHARS,
    WORKER_STATUSES,
    Card,
    CardStatus,
    HandoffBrief,
    MergeConflict,
    Priority,
    TrustLevel,
)
from hugin.notifications import notify_human
from hugin.report import diff_footprint
from hugin.sessions import SessionBackend, default_backends, shell_command
from hugin.store import BoardStore
from hugin.workspaces import OvnfsManager, WorkspaceManager

# Boilerplate human timeline actors excluded from parent high-trust constraints slice.
_BOILERPLATE_ACTORS = frozenset({"You (Approve)", "You (Merge & Done)", "You (Force Done)"})

DEFAULT_LOGS_DIR = Path.home() / ".local" / "share" / "hugin" / "logs"
TAKEOVER_BLOCK_REASON = "Taken over in an interactive session; unblock to hand it back to a worker."
TRANSIENT_BACKOFF_SECONDS = (60.0, 120.0, 240.0)


class WorkerRunner:
    """Runs workers asynchronously, persists full outputs, manages Review child-cards, Merge Queue, and Takeover."""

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
        decision_client: DecisionClient | None = None,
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
        self.decider = LifecycleDecider(
            decision_settings=self.settings.decision,
            review_settings=self.settings.review,
            client=decision_client,
            config_dir=config_dir,
        )
        self._lock = threading.Lock()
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
        handoff: HandoffBrief | None,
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
            if card.isolation == "ephemeral"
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
        brief = build_conflict_handoff(
            card=card,
            others=self._other_cards(card),
            old_preset=str(runs[-1]["preset"]) if runs else card.preset,
            logs_dir=self.logs_dir,
        )
        return f"{prompt}\n\n{brief.render_prompt()}"

    def _other_cards(self, card: Card) -> list[Card]:
        ids = self.store.merged_by(
            str(self._card_base_dir(card).resolve()), [c.path for c in card.merge_conflicts]
        )
        return [other for cid in ids if cid != card.id and (other := self.store.get_card(cid)) is not None]

    def spawn_review_child(
        self,
        parent_id: str,
        *,
        model: str | None = None,
        reason: str = "",
        origin: str = "user_direct",
    ) -> Card:
        """Create and dispatch an independent read-only Review child card using explicit --model."""
        parent = self.store.get_card(parent_id)
        if parent is None:
            raise ValueError(f"card {parent_id} not found")
        if parent.status != CardStatus.NEEDS_REVIEW:
            raise ValueError(f"card {parent_id} is not ready for review")
        review = self.settings.review
        if review.mode == "off":
            raise ValueError("review.mode is off")
        chosen_model = model or review.primary_model
        commit = parent.evidence.commit_sha if parent.evidence is not None else ""
        checkout = parent.active_checkout_path or parent.workspace_dir
        source = " | ".join(
            part
            for part in (
                f"branch: {parent.title}",
                f"commit: {commit}" if commit else "",
                f"checkout: {checkout}" if checkout else "",
            )
            if part
        )
        desc = f"Read-only review child of {parent.id}. Review the parent branch/PR/commit/checkout. {source}"
        if reason:
            desc += f"\nTrigger: {reason}"
        child = self.store.create_card(
            title=f"Deep review: {parent.title}",
            description=desc,
            workspace_dir=checkout,
            project_id=parent.project_id,
            project_prefix=parent.project_prefix,
            priority=Priority.DEEP,
            status=CardStatus.RUNNING,
            parent_id=parent.id,
            preset=parent.preset,
            model_override=chosen_model,
            inject_prompt=review.playbook,
            isolation="ephemeral",
            origin=origin,
            trust=TrustLevel.HIGH if origin == "user_direct" else TrustLevel.MEDIUM,
        )
        self.dispatch(child.id)
        return child

    def is_mergeable(self, card: Card) -> bool:
        """Whether the card holds changes in a checkout the Merge Queue can apply."""
        return (
            card.status == CardStatus.NEEDS_REVIEW
            and card.isolation == "mergeable"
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
        if drift := self._head_drift(card, ovnfs):
            self.store.abort_merge(card.id, drift)
            self._notify(f"{card.id} not merged: checkout HEAD moved since review")
            return
        result = ovnfs.apply_checkout(card.id, base_dir)
        if result.ok:
            done = self.store.complete_merge(card.id, base_dir=str(base_dir.resolve()), paths=result.applied)
            if done.status == CardStatus.DONE:
                self._end_sessions(card.id)
                ovnfs.remove_checkout(card.id, base_dir)
                self.store.set_active_workspace(card.id, checkout_path="", provider="")
                self._notify(f"{card.id} merged and Done")
        elif result.conflicts:
            self._resolve_conflict(card, ovnfs, refused=result.conflicts)
        else:
            self.store.abort_merge(card.id, f"ovnfs apply failed: {result.detail}")
            self._notify(f"{card.id} merge failed; see its timeline")

    def _resolve_conflict(
        self, card: Card, ovnfs: OvnfsManager, *, refused: Sequence[MergeConflict] = ()
    ) -> None:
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
        others = self._other_cards(current)
        triage = self.decider.triage_conflict(current, others, attempt=attempt)
        if triage.action == "ask_human":
            self.store.request_feedback(card.id, escalation_question(current, others))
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

    def _run_check_cmd(self, card: Card, *, cwd: Path, log_prefix: Path, cancel: threading.Event) -> tuple[int, str]:
        cmd = self.settings.review.check_cmd
        if not cmd:
            return 0, ""
        proc = subprocess.Popen(
            cmd,
            shell=True,
            cwd=cwd,
            text=True,
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env={**os.environ, CARD_ID_ENV: card.id},
        )
        while True:
            try:
                output, _ = proc.communicate(timeout=self.settings.session_poll_seconds)
                log_path = Path(f"{log_prefix}.check.log")
                log_path.write_text(output, encoding="utf-8")
                if proc.returncode != 0:
                    tail = "\n".join(output.strip().splitlines()[-self.settings.stderr_tail_lines :])
                    report = f"Check `{cmd}` exited {proc.returncode} (log: {log_path})\n```\n{tail}\n```"
                    return proc.returncode, report
                return 0, ""
            except subprocess.TimeoutExpired:
                if cancel.is_set():
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def stop_worker(self, card_id: str) -> bool:
        with self._lock:
            self._cancel_run_locked(card_id)
        return self._end_sessions(card_id)

    def enforce_worker_timeouts(self) -> int:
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
            reason = f"Worker circuit breaker timed out: elapsed={elapsed:.1f}s, limit={limit:.1f}s"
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
        self._cancel_reasons[card_id] = reason
        run = self._active_runs.get(card_id)
        if run is not None:
            run[1].set()

    def _end_sessions(self, card_id: str) -> bool:
        return any([backend.stop(card_id) for backend in self.backends])

    def _stop_after(self, card_id: str, transition: Callable[[], Card]) -> Card:
        with self._lock:
            card = transition()
            self._cancel_run_locked(card_id)
        self._end_sessions(card_id)
        return card

    def dispatch(
        self,
        card_id: str,
        *,
        reset_workspace: bool = False,
        handoff: HandoffBrief | None = None,
        resume: bool = False,
        resume_note: str = "",
        retries_used: int = 0,
    ) -> bool:
        with self._lock:
            return self._dispatch_locked(card_id, reset_workspace, handoff, resume, resume_note, retries_used)

    def _dispatch_locked(
        self,
        card_id: str,
        reset_workspace: bool,
        handoff: HandoffBrief | None,
        resume: bool,
        resume_note: str,
        retries_used: int = 0,
    ) -> bool:
        existing = self._active_runs.get(card_id)
        if existing is not None and existing[0].is_alive() and not existing[1].is_set():
            return False
        card = self.store.get_card(card_id)
        if card is None or card.status not in WORKER_STATUSES:
            return False
        cancel = threading.Event()
        t = threading.Thread(
            target=self._run_worker,
            args=(card_id, cancel, reset_workspace, handoff, resume, resume_note, retries_used),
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

    def _auto_review_reason(self, card: Card, fallback_diff: str) -> str:
        if card.status != CardStatus.NEEDS_REVIEW:
            return ""
        diff_stat = card.last_diff_stat or fallback_diff
        fp = diff_footprint(diff_stat)
        decision = self.decider.should_spawn_review(
            card,
            diff_lines=int(fp["total_add"]) + int(fp["total_del"]),
            diff_files=int(fp["files_changed"]),
            diff_stat=diff_stat,
        )
        return f"{decision.source}: {decision.reason}" if decision.action == "spawn_review" else ""

    def _run_worker(
        self,
        card_id: str,
        cancel: threading.Event,
        reset_workspace: bool,
        handoff: HandoffBrief | None,
        resume: bool,
        resume_note: str,
        retries_used: int = 0,
    ) -> None:
        attempt_id: str | None = None
        follow_up: Card | None = None
        auto_review_reason = ""
        close_done_session = False
        escalate_preset: str | None = None
        escalate_expected_version: int | None = None
        escalate_retries_used = retries_used
        resolving = False
        try:
            card = self.store.get_card(card_id)
            if card is None or cancel.is_set():
                return
            base_dir = self._card_base_dir(card)
            resolving = card.status == CardStatus.RESOLVING_CONFLICT
            if resolving:
                if not Path(card.active_checkout_path).is_dir():
                    raise RuntimeError(f"checkout {card.active_checkout_path!r} is gone")
                cwd, provider, fallback_note = Path(card.active_checkout_path), card.active_provider, ""
                resume = True
            elif self.adapter.name == "mock":
                cwd, provider, fallback_note = base_dir, "mock", ""
            else:
                resolved = self.workspaces.ensure_workspace(
                    base_dir=base_dir,
                    card_id=card_id,
                    isolation=card.isolation,
                    reset=reset_workspace,
                    require_isolated=card.origin == "agent_derived" and card.isolation == "ephemeral",
                )
                cwd, provider, fallback_note = resolved.path, resolved.provider, resolved.fallback_note

            backend = next(b for b in self.backends if b.can_start())
            self.store.set_active_workspace(card_id, checkout_path=str(cwd), provider=provider)
            prompt = self._build_prompt(
                card,
                handoff=handoff,
                provider=provider,
                cwd=cwd,
                resume_note=resume_note if resume else "",
            )
            model_label = card.model_override or card.preset
            start_msg = (
                f"Started {'resumed ' if resume else ''}{backend.name} turn "
                f"(model={model_label}, provider={provider}, cwd={cwd})."
            )
            if fallback_note:
                start_msg += f" [Fallback: {fallback_note}]"
            with self._lock:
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
            self._notify(f"{card_id} worker started ({model_label} · {provider})")

            res: WorkerRunResult | None = None
            retry_count = retries_used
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
                        pe = classify_provider_error(
                            f"{res.summary}\n{res.full_stdout}\n{res.full_stderr}\n{res.stderr_tail}"
                        )
                        if pe.kind != "unknown":
                            res.provider_error = pe
                except Exception as exc:
                    pe = classify_provider_error(str(exc))
                    res = WorkerRunResult(
                        exit_code=1,
                        commit_sha="non-git",
                        test_cmd="omp -p --wait-async",
                        summary=str(exc),
                        stderr_tail=str(exc),
                        full_stdout="",
                        full_stderr=str(exc),
                        provider_error=pe,
                    )

                if res.exit_code == 0:
                    break
                recovery = self.decider.classify_failure(
                    card,
                    exit_code=res.exit_code,
                    stderr_tail=res.stderr_tail or res.summary,
                    provider_kind=res.provider_error.kind,
                    provider_retryable=res.provider_error.retryable,
                    retries_used=retry_count,
                    max_retries=len(TRANSIENT_BACKOFF_SECONDS),
                )
                if recovery.action == "retry_same" and retry_count < len(TRANSIENT_BACKOFF_SECONDS):
                    delay = TRANSIENT_BACKOFF_SECONDS[retry_count]
                    retry_count += 1
                    with self._lock:
                        self.store.append_timeline(
                            card_id,
                            kind="ai",
                            actor=f"{self.adapter.name} Worker",
                            text=f"Retrying ({recovery.reason}); retry {retry_count}/{len(TRANSIENT_BACKOFF_SECONDS)} in {int(delay)}s",
                            trust=TrustLevel.MEDIUM,
                        )
                    if cancel.wait(delay):
                        return
                    continue
                if recovery.action == "escalate_preset" and not resolving:
                    stronger = next_preset(card.preset, self.settings.preset_escalation)
                    if stronger != card.preset:
                        escalate_preset = stronger
                        escalate_retries_used = retry_count + 1
                break

            if res is None:
                return
            out_path, err_path = self._persist_logs(card_id, attempt_id, res.full_stdout, res.full_stderr)
            ovnfs = self.workspaces.ovnfs_for(provider) if resolving else None
            unresolved = ovnfs.list_conflict_files(cwd) if ovnfs else []
            held_for_check = False
            check_exit, check_report = 0, ""
            if (
                res.exit_code == 0
                and not resolving
                and card.isolation != "ephemeral"
                and self.settings.review.check_cmd
            ):
                with self._lock:
                    cur_before_check = self.store.get_card(card_id)
                    if not cancel.is_set() and cur_before_check is not None and cur_before_check.status == CardStatus.NEEDS_REVIEW:
                        self.store.hold_for_check(card_id)
                        held_for_check = True
                if not cancel.is_set():
                    check_exit, check_report = self._run_check_cmd(
                        card, cwd=cwd, log_prefix=self.logs_dir / card_id / attempt_id, cancel=cancel
                    )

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
                elif current.status != CardStatus.RUNNING and not current.awaiting_decision:
                    self.store.set_output_path(card_id, out_path)
                    if check_exit != 0:
                        current = self.store.mark_check_failed(
                            card_id,
                            check_cmd=self.settings.review.check_cmd,
                            check_exit=check_exit,
                            report=check_report,
                        )
                    elif current.status == CardStatus.NEEDS_REVIEW:
                        auto_review_reason = self._auto_review_reason(current, res.diff_stat)
                    elif current.status == CardStatus.DONE:
                        close_done_session = True
                    outcome = current.status.value
                    toast = f"{card_id} report saved ({outcome})"
                elif res.exit_code == 0:
                    ephemeral = card.isolation == "ephemeral"
                    if held_for_check and check_exit == 0:
                        reviewed = self.store.mark_needs_review(
                            card_id=card_id,
                            commit_sha=res.commit_sha,
                            test_cmd=res.test_cmd,
                            summary=res.summary,
                            output_path=out_path,
                            diff_stat=res.diff_stat,
                        )
                    else:
                        reviewed = self.store.mark_needs_review(
                            card_id=card_id,
                            commit_sha="ephemeral-no-merge" if ephemeral else res.commit_sha,
                            test_cmd=res.test_cmd,
                            summary=res.summary,
                            output_path=out_path,
                            diff_stat="" if ephemeral else res.diff_stat,
                        )
                    if check_exit != 0:
                        reviewed = self.store.mark_check_failed(
                            card_id,
                            check_cmd=self.settings.review.check_cmd,
                            check_exit=check_exit,
                            report=check_report,
                        )
                    else:
                        auto_review_reason = self._auto_review_reason(reviewed, res.diff_stat)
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
                        mark_blocked=True,
                    )
                    blocked = self.store.get_card(card_id)
                    if blocked is not None:
                        escalate_expected_version = blocked.version
                        self._notify_human(blocked)
                    outcome, toast = "blocked_failed", f"{card_id} failed (exit={res.exit_code}); ready for Respawn"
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
                        self.store.record_attempt_failure(card_id, exit_code=1, stderr_tail=str(exc), mark_blocked=True)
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
                # Auto-escalate atomically under _lock only if no human touched the card since failure.
                if escalate_preset and not cancel.is_set() and escalate_expected_version is not None:
                    latest = self.store.get_card(card_id)
                    if (
                        latest is not None
                        and latest.version == escalate_expected_version
                        and latest.is_failed_run
                    ):
                        brief = build_handoff_brief(
                            self.store,
                            card_id=card_id,
                            new_preset=escalate_preset,
                            reset_workspace=False,
                            human_note="Auto-escalated by decision model",
                        )
                        self.store.respawn_card(
                            card_id=card_id,
                            new_preset=escalate_preset,
                            reset_workspace=False,
                            handoff=brief,
                        )
                        self._dispatch_locked(
                            card_id, False, brief, False, "", retries_used=escalate_retries_used
                        )
            if close_done_session:
                self._end_sessions(card_id)
            if follow_up is not None:
                self._enqueue_merge(follow_up)
            if auto_review_reason and not cancel.is_set():
                try:
                    child = self.spawn_review_child(
                        card_id, reason=auto_review_reason, origin="agent_derived"
                    )
                    self._notify(f"{card_id} spawned review child {child.id}")
                except Exception:
                    pass

    def cleanup_ephemeral_if_needed(self, card: Card) -> None:
        if card.isolation != "ephemeral" or not card.active_provider or card.active_provider in ("mock", "direct"):
            return
        self.workspaces.remove_workspace(
            base_dir=self._card_base_dir(card),
            card_id=card.id,
            provider=card.active_provider,
        )
        self.store.set_active_workspace(card.id, checkout_path="", provider="")

    def complete_card(self, card_id: str, *, note: str = "") -> Card:
        card = self._stop_after(card_id, lambda: self.store.force_done(card_id, note=note))
        self.cleanup_ephemeral_if_needed(card)
        return card

    def reject_card(self, card_id: str, *, comment: str = "") -> Card:
        card = self._stop_after(card_id, lambda: self.store.reject_card(card_id, comment=comment))
        self._notify_human(card)
        self.cleanup_ephemeral_if_needed(card)
        return card

    def block_card(self, card_id: str, *, reason: str) -> Card:
        card = self._stop_after(card_id, lambda: self.store.block_card(card_id, reason=reason))
        self._notify_human(card)
        return card

    def unblock_card(self, card_id: str, *, note: str) -> Card:
        self.stop_worker(card_id)
        self.wait_for(card_id)
        card = self.store.unblock_card(card_id, note=note)
        self.dispatch(card_id, reset_workspace=False, resume=True, resume_note=note)
        return card

    def takeover_card(self, card_id: str) -> dict[str, str]:
        live = any(backend.has_live_session(card_id) for backend in self.backends)
        with self._lock:
            card = self.store.get_card(card_id)
            if card is None:
                raise ValueError(f"card {card_id} not found")
            run = self._active_runs.get(card_id)
            watched = run is not None and run[0].is_alive() and not run[1].is_set()
            joined = live and (card.status not in WORKER_STATUSES or watched)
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
        reset_workspace: bool = False,
        note: str = "",
    ) -> HandoffBrief:
        self.stop_worker(card_id)
        card = self.store.get_card(card_id)
        if card is not None and reset_workspace and card.active_provider and self.adapter.name != "mock":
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
                    mark_blocked=False,
                )
        handoff = build_handoff_brief(
            self.store,
            card_id=card_id,
            new_preset=new_preset,
            reset_workspace=reset_workspace,
            human_note=note,
        )
        self.store.respawn_card(
            card_id=card_id, new_preset=new_preset, reset_workspace=reset_workspace, handoff=handoff
        )
        self.dispatch(card_id, reset_workspace=reset_workspace, handoff=handoff)
        return handoff

    def dispatch_unclaimed_running_cards(self) -> int:
        """Start queued running cards, oldest first, up to `max_concurrent_workers` active threads."""
        self.enforce_worker_timeouts()
        running = [c for c in self.store.list_cards(include_archived=False) if c.status == CardStatus.RUNNING]
        dispatched = 0
        with self._lock:
            active = sum(thread.is_alive() for thread, _ in self._active_runs.values())
            free = self.settings.max_concurrent_workers - active
            for card in running:
                if dispatched >= free:
                    break
                dispatched += self._dispatch_locked(card.id, False, None, False, "")
        return dispatched
