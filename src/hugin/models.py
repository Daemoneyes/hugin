"""Core domain models for Hugin."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from hugin.card_types import card_type_for

# Environment variable naming the card a worker process (and its MCP server) belongs to.
CARD_ID_ENV = "HUGIN_CARD_ID"
# "1" marks a human-present Take Over session; worker launches blank it so it is never inherited.
TAKEOVER_ENV = "HUGIN_TAKEOVER"
DEFAULT_PLAYBOOK = "prompts/implement.md"
REVIEW_PLAYBOOK = "prompts/review.md"
ISOLATION_MODES = ("ephemeral", "mergeable", "direct")
LEGACY_ISOLATION_MAP = {
    "ovnfs_ephemeral": "ephemeral",
    "ovnfs_mergeable": "mergeable",
    "ovnfs": "mergeable",
    "host_direct": "direct",
}
_PLAYBOOK_PATH = re.compile(r"prompts/[\w.-]+\.md")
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
# Operational caps for structured decision records, handoffs, and upstream context slices.
MAX_DECISION_ITEMS = 20
MAX_DECISION_FIELD_CHARS = 500
UPSTREAM_SLICE_SUMMARY_CHARS = 240
UPSTREAM_SLICE_TOTAL_CHARS = 1800
HANDOFF_EXTRA_NOTE_LIMIT = 2000
HANDOFF_PATH_LIMIT = 20
HANDOFF_SUMMARY_CHARS = 200
HANDOFF_STDERR_CHARS = 600
HANDOFF_DECISIONS_LIMIT = 5
HANDOFF_DECISION_CHARS = 120


def normalize_isolation(value: str) -> str:
    """Normalize semantic isolation mode (accepting legacy ovnfs_* names on migration/input)."""
    normalized = LEGACY_ISOLATION_MAP.get(value, value)
    if normalized not in ISOLATION_MODES:
        raise ValueError(f"unknown isolation {value!r}; expected one of {', '.join(ISOLATION_MODES)}")
    return normalized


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


def format_card_decisions(card: Card) -> str:
    """Compact one-line summary of a card's recorded decisions."""
    if not card.decisions:
        return ""
    parts = [
        f"[{d.category}] {d.choice[:HANDOFF_DECISION_CHARS]}"
        for d in card.decisions[:HANDOFF_DECISIONS_LIMIT]
    ]
    return "; ".join(parts)


@dataclass(slots=True)
class HandoffBrief:
    """Unified bounded handoff brief for both Respawn attempts and Merge Conflict retries."""

    card_id: str
    old_preset: str
    new_preset: str
    kind: str = "respawn"  # "respawn" | "conflict"
    preserve_workspace: bool = True
    last_exit_code: int | None = None
    stderr_tail: str = ""
    diff_stat: str = ""
    human_notes: list[str] = field(default_factory=list)
    extra_note: str = ""
    prev_commit_sha: str = ""
    conflicted_paths: list[str] = field(default_factory=list)
    card_summaries: list[str] = field(default_factory=list)

    def render_prompt(self) -> str:
        """Render a bounded deterministic Handoff Brief."""
        if self.kind == "conflict":
            hidden = len(self.conflicted_paths) - HANDOFF_PATH_LIMIT
            listed = ", ".join(self.conflicted_paths[:HANDOFF_PATH_LIMIT]) + (
                f" (+{hidden} more)" if hidden > 0 else ""
            )
            lines = [
                f"# Conflict Handoff Brief ({self.card_id})",
                "trust=medium: summaries and logs below are worker-reported; verify them against the files.",
                f"- Preset: {self.old_preset} -> {self.new_preset}",
                f"- Conflicted files: {listed}",
            ]
            if self.stderr_tail:
                lines.append(f"- Previous attempt failed:\n{self.stderr_tail[-HANDOFF_STDERR_CHARS:]}")
            if self.card_summaries:
                lines.append("## Cards")
                lines.extend(self.card_summaries)
            return "\n".join(lines)

        ws_mode = (
            "PRESERVED (continue from current checkout state)"
            if self.preserve_workspace
            else "RESET (clean checkout; previous failed diff archived below)"
        )
        lines = [
            f"# Attempt Handoff Brief ({self.card_id})",
            f"- Preset: {self.old_preset} -> {self.new_preset}",
            f"- Workspace isolation: {ws_mode}",
            f"- Last exit_code: {self.last_exit_code if self.last_exit_code is not None else 'n/a'}",
        ]
        if self.diff_stat:
            lines.append(f"- Diff stat: {self.diff_stat[:300]}")
        if self.stderr_tail:
            lines.append(f"- Last stderr tail:\n{self.stderr_tail[-HANDOFF_STDERR_CHARS:]}")
        if self.human_notes:
            lines.append("- Human high-trust constraints:")
            for note in self.human_notes[-5:]:
                lines.append(f"  * {note[:200]}")
        if self.prev_commit_sha:
            lines.append(
                f"- Previous evidence commit: {self.prev_commit_sha} "
                "(verify new changes before re-submitting)"
            )
        if self.extra_note:
            extra_note = self.extra_note
            if len(extra_note) > HANDOFF_EXTRA_NOTE_LIMIT:
                extra_note = extra_note[:HANDOFF_EXTRA_NOTE_LIMIT] + "... [truncated]"
            lines.append(f"- Respawn instruction: {extra_note}")
        return "\n".join(lines)


@dataclass(slots=True)
class Card:
    id: str
    title: str
    priority: Priority
    status: CardStatus
    parent_id: str | None
    depends_on_ids: list[str]
    dimmed: bool
    preset: str
    inject_prompt: str
    isolation: str
    origin: str
    trust: TrustLevel
    version: int
    created_at: float
    updated_at: float
    status_changed_at: float
    model_override: str = ""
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
    decisions: list[DecisionItem] = field(default_factory=list)
    decision_ack_required: bool = False
    # Card a Review card audits; `parent_id` stays the tree root, so it may differ.
    review_of: str | None = None

    @property
    def awaiting_decision(self) -> bool:
        """The worker asked a question and is paused until the human answers."""
        return self.status == CardStatus.BLOCKED and bool(self.feedback_question)

    @property
    def is_failed_run(self) -> bool:
        """Blocked because the latest worker attempt exited non-zero."""
        return self.status == CardStatus.BLOCKED and self.last_exit_code not in (None, 0)

    @property
    def kind(self) -> str:
        """Display tag derived from the playbook; a fix or bug title turns implementation work into BUG."""
        if self.inject_prompt == DEFAULT_PLAYBOOK and _BUG_TITLE.search(self.title):
            return "BUG"
        return card_type_for(self.inject_prompt).name

    def to_dict(self, timeline: list[TimelineEntry] | None = None) -> dict[str, Any]:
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
            "project_prefix": self.project_prefix,
            "priority": self.priority.value,
            "status": self.status.value,
            "parent_id": self.parent_id,
            "review_of": self.review_of,
            "depends_on_ids": list(self.depends_on_ids),
            "decisions": [d.to_dict() for d in self.decisions],
            "decision_ack_required": self.decision_ack_required,
            "dimmed": self.dimmed,
            "preset": self.preset,
            "model_override": self.model_override,
            "inject_prompt": self.inject_prompt,
            "isolation": self.isolation,
            "origin": self.origin,
            "trust": self.trust.value,
            "version": self.version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "status_changed_at": self.status_changed_at,
            "merge": {"attempt": self.merge_attempt, "conflicts": [c.path for c in self.merge_conflicts]},
            "session_id": self.session_id,
            "evidence": self.evidence.to_dict() if self.evidence else None,
            "feedback_request": {"question": self.feedback_question, "options": []} if self.feedback_question else None,
            "timeline": [e.to_dict() for e in (timeline or [])],
        }
