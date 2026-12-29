"""Per-folder Merge Queue plus the text handed to workers and humans when a merge conflicts."""

from __future__ import annotations

import re
import subprocess
import threading
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from hugin.models import MERGE_RESOLVE_ATTEMPTS, Card, MergeConflict

# Bounds that keep the Conflict Handoff Brief compact; the logs it points to hold everything.
BRIEF_PATH_LIMIT = 20
BRIEF_SUMMARY_CHARS = 200
BRIEF_STDERR_CHARS = 600
BRIEF_DECISIONS_LIMIT = 5
BRIEF_DECISION_CHARS = 120
GIT_HEAD_TIMEOUT_SECONDS = 5.0
_COMMIT_SHA = re.compile(r"[0-9a-fA-F]{7,64}")


def _git_head(repo: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        text=True,
        capture_output=True,
        timeout=GIT_HEAD_TIMEOUT_SECONDS,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _enclosing_repo(checkout: Path, rel: str) -> Path | None:
    path = checkout / rel
    for candidate in (path, *path.parents):
        if candidate == checkout:
            return None
        if (candidate / ".git").exists():
            return candidate
    return None


def reviewed_head_drift(checkout: Path, commit_sha: str, changed_paths: Callable[[], list[str]]) -> str:
    """Why the checkout no longer matches the reviewed commit; "" if it does or nothing is comparable.

    A checkout of a plain folder is compared through the git repositories holding its changes: the
    reviewed commit must still be the HEAD of one of them.
    """
    if not _COMMIT_SHA.fullmatch(commit_sha):
        return ""
    if (checkout / ".git").exists():
        repos = [checkout]
    else:
        repos = sorted({repo for rel in changed_paths() if (repo := _enclosing_repo(checkout, rel))})
    heads = {repo: _git_head(repo) for repo in repos}
    if not heads or any(head.startswith(commit_sha.lower()) for head in heads.values()):
        return ""
    found = ", ".join(f"{repo.relative_to(checkout)}@{head[:len(commit_sha)]}" for repo, head in heads.items())
    return (
        f"HEAD moved since evidence was recorded (reviewed {commit_sha}, now {found}); "
        "send the card back to re-verify, or finish it without merging"
    )


def _format_card_decisions(card: Card) -> str:
    if not card.decisions:
        return ""
    parts = [
        f"[{d.category}] {d.choice[:BRIEF_DECISION_CHARS]}"
        for d in card.decisions[:BRIEF_DECISIONS_LIMIT]
    ]
    return "; ".join(parts)


class MergeQueue:
    """FIFO per key with one consumer thread, so merges into one folder never run concurrently."""

    def __init__(self, handle: Callable[[str], None]) -> None:
        self._handle = handle
        self._lock = threading.Lock()
        self._queues: dict[str, deque[str]] = {}

    def put(self, key: str, card_id: str) -> None:
        with self._lock:
            pending = self._queues.get(key)
            if pending is not None:
                pending.append(card_id)
                return
            self._queues[key] = deque([card_id])
        threading.Thread(target=self._drain, args=(key,), daemon=True, name="hugin-merge").start()

    def _drain(self, key: str) -> None:
        while True:
            with self._lock:
                pending = self._queues[key]
                if not pending:
                    del self._queues[key]
                    return
                card_id = pending.popleft()
            self._handle(card_id)


def next_preset(current: str, ladder: Sequence[str]) -> str:
    """The preset one step stronger than `current`, or `current` when there is none."""
    if current not in ladder:
        return current
    return ladder[min(ladder.index(current) + 1, len(ladder) - 1)]


def _listed(paths: Sequence[str]) -> str:
    hidden = len(paths) - BRIEF_PATH_LIMIT
    return ", ".join(paths[:BRIEF_PATH_LIMIT]) + (f" (+{hidden} more)" if hidden > 0 else "")


def _describe(conflict: MergeConflict) -> str:
    kind = "has conflict markers" if conflict.markers else "no markers"
    return f"- {conflict.path} ({conflict.reason}; {kind})"


def resolution_prompt(card: Card, *, checkout: Path, base_dir: Path, decision: str = "") -> str:
    lines = [
        f"# Merge Conflict Resolution ({card.id}, attempt {card.merge_attempt} of {MERGE_RESOLVE_ATTEMPTS})",
        f"Your changes to \"{card.title}\" could not be merged into {base_dir} because it changed meanwhile.",
        f"Its newer files were pulled into YOUR checkout {checkout}. The main folder is untouched; "
        "work only inside your checkout.",
        "",
        "## Conflicted paths",
        *(_describe(c) for c in card.merge_conflicts),
        "",
        "## Steps",
        "1. Resolve every conflict, keeping the intent of both changes.",
        f"2. For a path without markers: make your copy identical to the one in {base_dir} (delete it if "
        f"it is gone there), run `ovnfs pull {checkout.name}`, then re-apply your change.",
        "3. Re-run the project's verify gates.",
        f"4. Call card_submit_evidence for {card.id} with the gate command and its real exit code. "
        "The merge is retried only with passing evidence.",
        "If both changes cannot be true at once, do not pick one: call card_request_decision for "
        f"{card.id} with a plain-English choice between A and B (no conflict markers, no diffs), "
        "then end your turn.",
    ]
    if decision.strip():
        lines += ["", f"Human decision: {decision.strip()}"]
    return "\n".join(lines)


@dataclass(slots=True)
class ConflictHandoff:
    """Compact context for the retry turn: facts and read-only log pointers, never raw transcripts."""

    card: Card
    others: list[Card]
    old_preset: str
    logs_dir: Path

    def _summary(self, card: Card, role: str) -> list[str]:
        summary = card.evidence.summary if card.evidence else "no worker summary"
        lines = [
            f"- {card.id} ({role}): \"{card.title}\"; status={card.status.value}; "
            f"{summary[:BRIEF_SUMMARY_CHARS]}",
        ]
        decisions = _format_card_decisions(card)
        if decisions:
            lines.append(f"  decisions: {decisions}")
        lines.append(f"  logs (read-only): {self.logs_dir / card.id}/")
        return lines

    def render_prompt(self) -> str:
        lines = [
            f"# Conflict Handoff Brief ({self.card.id})",
            "trust=medium: summaries and logs below are worker-reported; verify them against the files.",
            f"- Preset: {self.old_preset} -> {self.card.preset}",
            f"- Conflicted files: {_listed([c.path for c in self.card.merge_conflicts])}",
        ]
        if self.card.last_stderr_tail:
            lines.append(f"- Previous attempt failed:\n{self.card.last_stderr_tail[-BRIEF_STDERR_CHARS:]}")
        lines.append("## Cards")
        lines += self._summary(self.card, "this card")
        for other in self.others:
            lines += self._summary(other, "merged the conflicting files")
        if not self.others:
            lines.append("- The other change was not merged by Hugin (the main folder was edited directly).")
        return "\n".join(lines)


def escalation_question(card: Card, others: list[Card]) -> str:
    """A plain-English A or B choice; the human never sees or edits conflict markers."""
    names = " and ".join(f"{o.id} \"{o.title}\"" for o in others)
    theirs = names or "the current content of the main folder"
    paths = _listed([c.path for c in card.merge_conflicts])
    decision_lines: list[str] = []
    if own_dec := _format_card_decisions(card):
        decision_lines.append(f"- {card.id} decisions: {own_dec}")
    for other in others:
        if other_dec := _format_card_decisions(other):
            decision_lines.append(f"- {other.id} decisions: {other_dec}")
    decision_block = ("\nRecorded decisions:\n" + "\n".join(decision_lines) + "\n") if decision_lines else ""
    return (
        f"{card.id} could not be merged automatically after {MERGE_RESOLVE_ATTEMPTS} attempts, "
        "so nothing was written to the main folder.\n"
        f"{card.id} \"{card.title}\" collides with {theirs} in: {paths}.\n"
        f"{decision_block}"
        f"A) Keep what is already in the main folder ({theirs}); {card.id} adapts or drops its "
        "overlapping change.\n"
        f"B) {card.id} wins: apply \"{card.title}\" over the overlapping part of the main folder.\n"
        "Reply A, B, or say in your own words what should happen."
    )
