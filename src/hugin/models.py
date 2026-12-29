"""Core domain models for Hugin."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

# Environment variable naming the card a worker process (and its MCP server) belongs to.
CARD_ID_ENV = "HUGIN_CARD_ID"
DEFAULT_PLAYBOOK = "prompts/implement.md"
ISOLATION_MODES = ("ovnfs_ephemeral", "ovnfs_mergeable", "host_direct")
ISOLATION_ALIASES = {"ovnfs": "ovnfs_mergeable"}
_PLAYBOOK_PATH = re.compile(r"prompts/[\w.-]+\.md")
_PLAYBOOK_KINDS = {
    "prompts/research.md": "SPIKE",
    "prompts/orchestrate.md": "SPIKE",
    DEFAULT_PLAYBOOK: "FEAT",
    "prompts/rca.md": "RCA",
    "prompts/review.md": "REVIEW",
    "prompts/draft.md": "CHORE",
}
_FALLBACK_KIND = "FEAT"
_BUG_TITLE = re.compile(r"\b(?:fix(?:es|ed)?|bug(?:s|fix(?:es)?)?|hotfix)\b", re.IGNORECASE)
# Conflict-resolution turns a worker gets (the second on a stronger preset) before a human is asked.
MERGE_RESOLVE_ATTEMPTS = 2
# Allowed categories for structured tradeoff decisions recorded by workers.
DECISION_CATEGORIES = (
    "reuse_vs_new",
    "contract_change",
    "behavior_boundary",
    "scope_cut",
    "assumption",
)
_DECISION_KEYS = frozenset({"category", "choice", "alternatives", "reason", "risk", "needs_human_ack"})
# Operational caps for structured decision records and upstream context slices.
MAX_DECISION_ITEMS = 20
MAX_DECISION_FIELD_CHARS = 500
UPSTREAM_SLICE_SUMMARY_CHARS = 240
UPSTREAM_SLICE_TOTAL_CHARS = 1800


def is_playbook_path(value: str) -> bool:
    """True for a playbook file reference; anything else is free-form task text."""
    return _PLAYBOOK_PATH.fullmatch(value) is not None


class Priority(StrEnum):
    P0 = "P0"
    P1 = "P1"
    P2 = "P2"
    P3 = "P3"
    DEEP = "DEEP"


class CardStatus(StrEnum):
    AWAITING_APPROVAL = "awaiting_approval"
    RUNNING = "running"
    NEEDS_REVIEW = "needs_review"
    BLOCKED = "blocked"
    FAILED = "failed"
    DONE = "done"
    ARCHIVED = "archived"
    MERGING = "merging"
    RESOLVING_CONFLICT = "resolving_conflict"


# Statuses in which a worker turn runs for the card.
WORKER_STATUSES = (CardStatus.RUNNING, CardStatus.RESOLVING_CONFLICT)
# Statuses owned by the Merge Queue: only a successful apply may complete such a card.
MERGE_STATUSES = (CardStatus.MERGING, CardStatus.RESOLVING_CONFLICT)


class TrustLevel(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


@dataclass(slots=True)
class Project:
    id: str
    prefix: str
    name: str = ""
    created_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "prefix": self.prefix,
            "created_at": self.created_at,
        }


@dataclass(slots=True)
class TimelineEntry:
    id: int
    card_id: str
    ts: float
    kind: str
    actor: str
    text: str
    trust: TrustLevel = TrustLevel.MEDIUM

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "card_id": self.card_id,
            "ts": self.ts,
            "kind": self.kind,
            "actor": self.actor,
            "text": self.text,
            "trust": self.trust.value,
        }


@dataclass(slots=True)
class DecisionItem:
    """One structured tradeoff or implicit decision recorded during a card's execution."""

    category: str
    choice: str
    alternatives: str
    reason: str
    risk: str
    needs_human_ack: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "choice": self.choice,
            "alternatives": self.alternatives,
            "reason": self.reason,
            "risk": self.risk,
            "needs_human_ack": self.needs_human_ack,
        }


def parse_decisions(raw: Any) -> list[DecisionItem]:
    """Strictly validate and normalize structured decision items from MCP or JSON storage."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("decisions must be a list of decision objects")
    if len(raw) > MAX_DECISION_ITEMS:
        raise ValueError(f"decisions exceeds limit of {MAX_DECISION_ITEMS} items")
    items: list[DecisionItem] = []
    for entry in raw:
        if isinstance(entry, DecisionItem):
            item = entry
        elif isinstance(entry, dict):
            unknown = set(entry.keys()) - _DECISION_KEYS
            if unknown:
                raise ValueError(f"unknown decision field(s): {', '.join(sorted(unknown))}")
            missing = _DECISION_KEYS - set(entry.keys())
            if missing:
                raise ValueError(f"missing decision field(s): {', '.join(sorted(missing))}")
            ack = entry["needs_human_ack"]
            if not isinstance(ack, bool):
                raise ValueError("needs_human_ack must be a JSON boolean")
            category = str(entry["category"]).strip()
            if category not in DECISION_CATEGORIES:
                raise ValueError(
                    f"invalid decision category {category!r}; expected one of {', '.join(DECISION_CATEGORIES)}"
                )
            item = DecisionItem(
                category=category,
                choice=str(entry["choice"]).strip()[:MAX_DECISION_FIELD_CHARS],
                alternatives=str(entry["alternatives"]).strip()[:MAX_DECISION_FIELD_CHARS],
                reason=str(entry["reason"]).strip()[:MAX_DECISION_FIELD_CHARS],
                risk=str(entry["risk"]).strip()[:MAX_DECISION_FIELD_CHARS],
                needs_human_ack=ack,
            )
        else:
            raise ValueError("each decision entry must be an object")
        if item.category not in DECISION_CATEGORIES:
            raise ValueError(
                f"invalid decision category {item.category!r}; expected one of {', '.join(DECISION_CATEGORIES)}"
            )
        if not isinstance(item.needs_human_ack, bool):
            raise ValueError("needs_human_ack must be a boolean")
        # Contract changes always require explicit human acknowledgment regardless of caller flag.
        if item.category == "contract_change" and not item.needs_human_ack:
            item = DecisionItem(
                category=item.category,
                choice=item.choice,
                alternatives=item.alternatives,
                reason=item.reason,
                risk=item.risk,
                needs_human_ack=True,
            )
        items.append(item)
    return items


@dataclass(slots=True)
class Evidence:
    commit_sha: str
    test_cmd: str
    exit_code: int
    summary: str
    diff_stat: str = ""
    diff_text: str = ""
    decisions: list[DecisionItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "commit_sha": self.commit_sha,
            "test_cmd": self.test_cmd,
            "exit_code": self.exit_code,
            "summary": self.summary,
            "diff_stat": self.diff_stat,
            "diff": self.diff_text or self.diff_stat,
            "decisions": [d.to_dict() for d in self.decisions],
        }


@dataclass(slots=True)
class MergeConflict:
    """A path that could not be merged between a card checkout and its main folder."""

    path: str
    reason: str
    # Text conflicts are marked inside the file; binary and delete/modify conflicts are not.
    markers: bool = False


ATTEMPT_HANDOFF_EXTRA_NOTE_LIMIT = 2000


@dataclass(slots=True)
class AttemptHandoff:
    card_id: str
    old_preset: str
    new_preset: str
    preserve_ovnfs: bool
    last_exit_code: int | None
    stderr_tail: str
    diff_stat: str
    human_notes: list[str] = field(default_factory=list)
    extra_note: str = ""
    prev_commit_sha: str = ""

    def render_prompt(self) -> str:
        """Render a bounded <=500-token deterministic Attempt Handoff Brief."""
        ovnfs_mode = (
            "PRESERVED (continue from current ovnfs checkout state)"
            if self.preserve_ovnfs
            else "RESET (clean ovnfs checkout; previous failed diff archived below)"
        )
        lines = [
            f"# Attempt Handoff Brief ({self.card_id})",
            f"- Preset: {self.old_preset} -> {self.new_preset}",
            f"- Isolation ovnfs: {ovnfs_mode}",
            f"- Last exit_code: {self.last_exit_code if self.last_exit_code is not None else 'n/a'}",
        ]
        if self.diff_stat:
            lines.append(f"- Diff stat: {self.diff_stat[:300]}")
        if self.stderr_tail:
            lines.append(f"- Last stderr tail:\n{self.stderr_tail[-600:]}")
        if self.human_notes:
            lines.append("- Human high-trust constraints:")
            for n in self.human_notes[-5:]:
                lines.append(f"  * {n[:200]}")
        if self.prev_commit_sha:
            lines.append(
                f"- Previous evidence commit: {self.prev_commit_sha} "
                "(verify new changes before re-submitting)"
            )
        if self.extra_note:
            extra_note = self.extra_note
            if len(extra_note) > ATTEMPT_HANDOFF_EXTRA_NOTE_LIMIT:
                extra_note = extra_note[:ATTEMPT_HANDOFF_EXTRA_NOTE_LIMIT] + "... [truncated]"
            lines.append(f"- Respawn instruction: {extra_note}")
        return "\n".join(lines)


@dataclass(slots=True)
class Card:
    id: str
    title: str
    priority: Priority
    lane: str
    status: CardStatus
    parent_id: str | None
    depends_on_id: str | None
    dimmed: bool
    preset: str
    recommended_preset: str
    inject_prompt: str
    recommended_prompt: str
    isolation: str
    recommended_isolation: str
    route_matched: str
    origin: str
    trust: TrustLevel
    version: int
    created_at: float
    updated_at: float
    status_changed_at: float
    approved_sha: str | None = None
    session_id: str = ""
    evidence: Evidence | None = None
    feedback_question: str | None = None
    last_exit_code: int | None = None
    last_stderr_tail: str = ""
    last_diff_stat: str = ""
    description: str = ""
    workspace_dir: str = ""
    blocked_reason: str = ""
    last_output_path: str = ""
    active_checkout_path: str = ""
    active_provider: str = ""
    project_id: str = "default"
    project_prefix: str = "HUG"
    merge_attempt: int = 0
    merge_conflicts: list[MergeConflict] = field(default_factory=list)
    depends_on_ids: list[str] = field(default_factory=list)
    decisions: list[DecisionItem] = field(default_factory=list)
    decision_ack_required: bool = False
    # Automatic fix turns the review gate has spent since the last human input.
    review_round: int = 0

    @property
    def project(self) -> str:
        return self.project_id

    @property
    def prefix(self) -> str:
        return self.project_prefix

    @property
    def awaiting_decision(self) -> bool:
        """The worker asked a question and is paused until the human answers."""
        return self.status == CardStatus.BLOCKED and bool(self.feedback_question)

    @property
    def kind(self) -> str:
        """Display tag derived from the playbook; a fix or bug title turns implementation work into BUG."""
        if self.inject_prompt == DEFAULT_PLAYBOOK and _BUG_TITLE.search(self.title):
            return "BUG"
        return _PLAYBOOK_KINDS.get(self.inject_prompt, _FALLBACK_KIND)

    def to_dict(self, timeline: list[TimelineEntry] | None = None, overlap: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "kind": self.kind,
            "description": self.description,
            "workspace_dir": self.workspace_dir,
            "blocked_reason": self.blocked_reason,
            "last_output_path": self.last_output_path,
            "active_checkout_path": self.active_checkout_path,
            "active_provider": self.active_provider,
            "project_id": self.project_id,
            "project": self.project_id,
            "project_prefix": self.project_prefix,
            "prefix": self.project_prefix,
            "priority": self.priority.value,
            "lane": self.lane,
            "status": self.status.value,
            "parent_id": self.parent_id,
            "depends_on": self.depends_on_id,
            "depends_on_ids": list(self.depends_on_ids),
            "decisions": [d.to_dict() for d in self.decisions],
            "decision_ack_required": self.decision_ack_required,
            "review_round": self.review_round,
            "dimmed": self.dimmed,
            "preset": self.preset,
            "recommended_preset": self.recommended_preset,
            "inject_prompt": self.inject_prompt,
            "recommended_prompt": self.recommended_prompt,
            "isolation": self.isolation,
            "recommended_isolation": self.recommended_isolation,
            "route_matched": self.route_matched,
            "origin": self.origin,
            "trust": self.trust.value,
            "version": self.version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "status_changed_at": self.status_changed_at,
            "approved_sha": self.approved_sha,
            "merge": {"attempt": self.merge_attempt, "conflicts": [c.path for c in self.merge_conflicts]},
            "session_id": self.session_id,
            "evidence": self.evidence.to_dict() if self.evidence else None,
            "feedback_request": {"question": self.feedback_question, "options": []} if self.feedback_question else None,
            "overlap": overlap,
            "timeline": [e.to_dict() for e in (timeline or [])],
        }
