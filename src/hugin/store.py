"""SQLite WAL durable store for Hugin board state, CAS updates, dependencies, and maintenance."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Protocol

from hugin.card_types import card_type_for
from hugin.config import ReviewSettings, RuntimeSettings, load_settings
from hugin.export import export_board
from hugin.models import (
    DEFAULT_PLAYBOOK,
    MERGE_RESOLVE_ATTEMPTS,
    MERGE_STATUSES,
    UPSTREAM_SLICE_SUMMARY_CHARS,
    Card,
    CardStatus,
    DecisionItem,
    Evidence,
    HandoffBrief,
    MergeConflict,
    Priority,
    Project,
    TimelineEntry,
    TrustLevel,
    is_playbook_path,
    normalize_isolation,
    parse_decisions,
)
from hugin.schema import SCHEMA_SQL, migrate_schema

SECONDS_PER_HOUR = 3600.0
DEFAULT_DONE_ARCHIVE_HOURS = 72.0
DEFAULT_BLOCKED_DIM_HOURS = 48.0
_LAST_ACTIVITY_SQL = (
    "MAX(status_changed_at, updated_at, COALESCE((SELECT MAX(ts) FROM timeline WHERE card_id = cards.id), 0))"
)
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PROJECT_PREFIX_RE = re.compile(r"^[A-Z][A-Z0-9]{0,15}$")


class Clock(Protocol):
    def now(self) -> float: ...


class WallClock:
    def now(self) -> float:
        return time.time()


class SimulatedClock:
    def __init__(self, start_epoch: float = 1_700_000_000.0) -> None:
        self._now = start_epoch

    def now(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


class CasConflictError(RuntimeError):
    """Raised when optimistic CAS version check fails on a concurrent card edit."""


class BoardStore:
    def __init__(
        self,
        db_path: Path | str,
        clock: Clock | None = None,
        *,
        project_id: str | None = None,
        project_prefix: str | None = None,
        config_dir: Path | None = None,
    ) -> None:
        self.config_dir = config_dir
        self._review_playbook = load_settings(config_dir).review.playbook
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.clock: Clock = clock or WallClock()
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA_SQL)
        migrate_schema(self._conn)

        self.project_id = self._normalize_project_id(project_id or "default")
        self.project_prefix = self._normalize_project_prefix(project_prefix or "HUG")
        self._initialize_project_registry()
        self._conn.commit()

    @staticmethod
    def _normalize_project_id(project_id: str) -> str:
        clean = project_id.strip()
        if not _PROJECT_ID_RE.fullmatch(clean):
            raise ValueError(f"invalid project_id {project_id!r}")
        return clean

    @staticmethod
    def _normalize_project_prefix(prefix: str) -> str:
        clean = prefix.strip().upper()
        if not _PROJECT_PREFIX_RE.fullmatch(clean):
            raise ValueError(f"invalid project_prefix {prefix!r}")
        return clean

    def _ensure_project(self, project_id: str, prefix: str, name: str = "") -> None:
        row = self._conn.execute("SELECT id, prefix FROM projects WHERE id = ?", (project_id,)).fetchone()
        if row is not None:
            if str(row["prefix"]) != prefix:
                raise ValueError(
                    f"project {project_id!r} already registered with prefix {row['prefix']!r}, not {prefix!r}"
                )
            return
        conflict = self._conn.execute("SELECT id FROM projects WHERE prefix = ?", (prefix,)).fetchone()
        if conflict is not None and str(conflict["id"]) != project_id:
            raise ValueError(f"project prefix {prefix!r} is already used by project {conflict['id']!r}")
        now = self.clock.now()
        self._conn.execute(
            "INSERT INTO projects (id, prefix, name, created_at) VALUES (?, ?, ?, ?)",
            (project_id, prefix, name or project_id, now),
        )
        self._conn.execute(
            "INSERT OR IGNORE INTO project_sequences (project_id, last_number) VALUES (?, 0)",
            (project_id,),
        )

    def _initialize_project_registry(self) -> None:
        self._ensure_project(self.project_id, self.project_prefix)
        rows = self._conn.execute("SELECT id, project_id, project_prefix FROM cards").fetchall()
        max_by_project: dict[str, int] = {}
        for row in rows:
            pid = self._normalize_project_id(str(row["project_id"] or "default"))
            raw_prefix = str(row["project_prefix"] or "")
            card_id = str(row["id"])
            if not raw_prefix:
                match = re.match(r"^([A-Z][A-Z0-9]{0,15})-(\d+)$", card_id.upper())
                raw_prefix = match.group(1) if match else self.project_prefix
            prefix = self._normalize_project_prefix(raw_prefix)
            self._ensure_project(pid, prefix)
            exact = re.fullmatch(rf"{re.escape(prefix)}-(\d+)", card_id)
            if exact:
                num = int(exact.group(1))
                if num > max_by_project.get(pid, 0):
                    max_by_project[pid] = num
        for pid, num in max_by_project.items():
            cur = self._conn.execute(
                "SELECT last_number FROM project_sequences WHERE project_id = ?", (pid,)
            ).fetchone()
            if cur is None or int(cur["last_number"] or 0) < num:
                self._conn.execute(
                    "INSERT OR REPLACE INTO project_sequences (project_id, last_number) VALUES (?, ?)",
                    (pid, num),
                )

    def create_project(self, project_id: str, prefix: str, name: str = "") -> Project:
        pid = self._normalize_project_id(project_id)
        pref = self._normalize_project_prefix(prefix)
        with self._lock:
            self._ensure_project(pid, pref, name=name)
            self._conn.commit()
            proj = self.get_project(pid)
            assert proj is not None
            return proj

    def get_project(self, project_id: str) -> Project | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
            if row is None:
                return None
            return Project(
                id=str(row["id"]),
                prefix=str(row["prefix"]),
                name=str(row["name"]),
                created_at=float(row["created_at"]),
            )

    def list_projects(self) -> list[Project]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM projects ORDER BY created_at ASC, id ASC").fetchall()
            return [
                Project(
                    id=str(r["id"]),
                    prefix=str(r["prefix"]),
                    name=str(r["name"]),
                    created_at=float(r["created_at"]),
                )
                for r in rows
            ]

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _get_dependency_ids(self, card_id: str) -> list[str]:
        rows = self._conn.execute(
            "SELECT depends_on_id FROM card_dependencies WHERE card_id = ? ORDER BY depends_on_id ASC",
            (card_id,),
        ).fetchall()
        return [str(r["depends_on_id"]) for r in rows]

    def _row_to_card(self, row: sqlite3.Row) -> Card:
        ev: Evidence | None = None
        if row["evidence_json"]:
            data = json.loads(row["evidence_json"])
            ev_decisions = parse_decisions(data.get("decisions")) if data.get("decisions") else []
            ev = Evidence(
                commit_sha=str(data.get("commit_sha", "")),
                test_cmd=str(data.get("test_cmd", "")),
                exit_code=int(data.get("exit_code", 1)),
                summary=str(data.get("summary", "")),
                diff_stat=str(data.get("diff_stat", "")),
                diff_text=str(data.get("diff_text", "")),
                decisions=ev_decisions,
            )
        raw_conflicts = json.loads(row["merge_conflicts"] or "[]")
        conflicts = [
            MergeConflict(
                path=str(item["path"]),
                reason=str(item.get("reason", "")),
                markers=bool(item.get("markers")),
            )
            for item in raw_conflicts
        ]
        raw_decisions = json.loads(row["decisions_json"] or "[]")
        decisions = parse_decisions(raw_decisions) if raw_decisions else []
        card_id = str(row["id"])
        dep_ids = self._get_dependency_ids(card_id)
        return Card(
            id=card_id,
            title=str(row["title"]),
            priority=Priority(str(row["priority"])),
            status=CardStatus(str(row["status"])),
            parent_id=row["parent_id"],
            review_of=row["review_of"],
            depends_on_ids=dep_ids,
            dimmed=bool(row["dimmed"]),
            preset=str(row["preset"]),
            model_override=str(row["model_override"] or ""),
            inject_prompt=str(row["inject_prompt"]),
            isolation=normalize_isolation(str(row["isolation"])),
            origin=str(row["origin"]),
            trust=TrustLevel(str(row["trust"])),
            version=int(row["version"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            status_changed_at=float(row["status_changed_at"]),
            session_id=str(row["session_id"]),
            evidence=ev,
            feedback_question=row["feedback_question"],
            last_exit_code=row["last_exit_code"],
            last_stderr_tail=str(row["last_stderr_tail"] or ""),
            last_diff_stat=str(row["last_diff_stat"] or ""),
            description=str(row["description"] or ""),
            workspace_dir=str(row["workspace_dir"] or ""),
            blocked_reason=str(row["blocked_reason"] or ""),
            last_output_path=str(row["last_output_path"] or ""),
            active_checkout_path=str(row["active_checkout_path"] or ""),
            active_provider=str(row["active_provider"] or ""),
            project_id=str(row["project_id"] or "default"),
            project_prefix=str(row["project_prefix"] or "HUG"),
            merge_attempt=int(row["merge_attempt"] or 0),
            merge_conflicts=conflicts,
            decisions=decisions,
            decision_ack_required=bool(row["decision_ack_required"]),
        )

    def _next_card_id(self, project_id: str, prefix: str) -> str:
        row = self._conn.execute(
            "SELECT last_number FROM project_sequences WHERE project_id = ?", (project_id,)
        ).fetchone()
        next_num = (int(row["last_number"]) if row is not None else 0) + 1
        self._conn.execute(
            "INSERT OR REPLACE INTO project_sequences (project_id, last_number) VALUES (?, ?)",
            (project_id, next_num),
        )
        return f"{prefix}-{next_num}"

    @staticmethod
    def _normalize_dep_ids(depends_on_ids: list[str] | tuple[str, ...] | None) -> list[str]:
        if not depends_on_ids:
            return []
        seen: dict[str, None] = {}
        for dep in depends_on_ids:
            clean = str(dep).strip()
            if clean:
                seen[clean] = None
        return list(seen)

    def _start_status_locked(self, dep_ids: list[str]) -> CardStatus:
        for dep_id in dep_ids:
            dep = self.get_card(dep_id)
            if dep is None:
                raise ValueError(f"dependency card {dep_id} not found")
            if dep.status not in (CardStatus.DONE, CardStatus.ARCHIVED):
                return CardStatus.BLOCKED
        return CardStatus.RUNNING

    def start_status(self, *, depends_on_ids: list[str] | tuple[str, ...] | None = None) -> CardStatus:
        """Status of a card cleared to start: Blocked while any dependency is open."""
        dep_list = self._normalize_dep_ids(depends_on_ids)
        with self._lock:
            return self._start_status_locked(dep_list)

    def create_card(
        self,
        *,
        title: str,
        description: str = "",
        workspace_dir: str = "",
        card_id: str | None = None,
        project_id: str | None = None,
        project_prefix: str | None = None,
        priority: Priority = Priority.P1,
        status: CardStatus | None = CardStatus.AWAITING_APPROVAL,
        parent_id: str | None = None,
        depends_on_ids: list[str] | tuple[str, ...] | None = None,
        auto_start: bool = False,
        preset: str | None = None,
        model_override: str = "",
        inject_prompt: str = DEFAULT_PLAYBOOK,
        isolation: str | None = None,
        origin: str = "user_direct",
        trust: TrustLevel = TrustLevel.HIGH,
        max_siblings: int | None = None,
        review_of: str | None = None,
    ) -> Card:
        """Create a card; unset preset and isolation come from the playbook's card type.

        `max_siblings` rejects a subtask whose parent already has that many children.
        """
        dep_list = self._normalize_dep_ids(depends_on_ids)
        spec = card_type_for(inject_prompt, self.config_dir, review_playbook=self._review_playbook)
        preset = preset or spec.preset
        norm_isolation = normalize_isolation(isolation or spec.isolation)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if parent_id is not None:
                    parent = self.get_card(parent_id)
                    if parent is None:
                        raise ValueError(f"parent card {parent_id} not found")
                    if parent.parent_id is not None:
                        raise ValueError("Hugin enforces strictly 1-level subtasks (no 2-level nesting)")
                    if max_siblings is not None:
                        children = self._conn.execute(
                            "SELECT COUNT(*) FROM cards WHERE parent_id = ? AND review_of IS NULL",
                            (parent_id,),
                        ).fetchone()[0]
                        if children >= max_siblings:
                            raise ValueError(
                                f"card {parent_id} already has {children} child cards "
                                f"(max_children_per_parent={max_siblings})"
                            )
                    if not workspace_dir and parent.workspace_dir:
                        workspace_dir = parent.workspace_dir
                    card_project_id = parent.project_id
                    card_project_prefix = parent.project_prefix
                    if project_id and self._normalize_project_id(project_id) != card_project_id:
                        raise ValueError("subtasks must belong to the parent project's sequence")
                    if project_prefix and self._normalize_project_prefix(project_prefix) != card_project_prefix:
                        raise ValueError("subtasks must use the parent project's prefix")
                else:
                    card_project_id = self._normalize_project_id(project_id or self.project_id)
                    if project_prefix is not None:
                        card_project_prefix = self._normalize_project_prefix(project_prefix)
                    else:
                        existing_project = self._conn.execute(
                            "SELECT prefix FROM projects WHERE id = ?", (card_project_id,)
                        ).fetchone()
                        if existing_project:
                            card_project_prefix = self._normalize_project_prefix(str(existing_project["prefix"]))
                        elif card_id:
                            explicit_prefix = re.match(r"^([A-Z][A-Z0-9]{0,15})-", card_id.upper())
                            card_project_prefix = self._normalize_project_prefix(
                                explicit_prefix.group(1) if explicit_prefix else self.project_prefix
                            )
                        else:
                            card_project_prefix = self._normalize_project_prefix(self.project_prefix)

                self._ensure_project(card_project_id, card_project_prefix)
                cid = card_id or self._next_card_id(card_project_id, card_project_prefix)
                for dep in dep_list:
                    if dep == cid:
                        raise ValueError(f"card {cid} cannot depend on itself")
                    if parent_id is not None and dep == parent_id:
                        raise ValueError(f"card {cid} cannot depend on its own parent {parent_id}")
                    if self.get_card(dep) is None:
                        raise ValueError(f"dependency card {dep} not found")

                resolved_status = (
                    self._start_status_locked(dep_list)
                    if auto_start
                    else (status if status is not None else CardStatus.AWAITING_APPROVAL)
                )
                now = self.clock.now()
                sess_id = str(uuid.uuid4())
                self._conn.execute(
                    """
                    INSERT INTO cards (
                        id, title, description, workspace_dir, priority, status, parent_id, dimmed,
                        preset, model_override, inject_prompt, isolation, origin, trust,
                        version, created_at, updated_at, status_changed_at, session_id,
                        project_id, project_prefix, review_of
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cid,
                        title,
                        description,
                        workspace_dir,
                        priority.value,
                        resolved_status.value,
                        parent_id,
                        preset,
                        model_override,
                        inject_prompt,
                        norm_isolation,
                        origin,
                        trust.value,
                        now,
                        now,
                        now,
                        sess_id,
                        card_project_id,
                        card_project_prefix,
                        review_of,
                    ),
                )
                for dep in dep_list:
                    self._conn.execute(
                        "INSERT INTO card_dependencies (card_id, depends_on_id) VALUES (?, ?)",
                        (cid, dep),
                    )
                if card_id is not None:
                    exact = re.fullmatch(rf"{re.escape(card_project_prefix)}-(\d+)", cid)
                    if exact:
                        explicit_number = int(exact.group(1))
                        seq = self._conn.execute(
                            "SELECT last_number FROM project_sequences WHERE project_id = ?",
                            (card_project_id,),
                        ).fetchone()
                        if seq is None or explicit_number > int(seq["last_number"] or 0):
                            self._conn.execute(
                                "UPDATE project_sequences SET last_number = ? WHERE project_id = ?",
                                (explicit_number, card_project_id),
                            )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            return self._require(cid)

    def create_review_card(
        self,
        target_id: str,
        review: ReviewSettings,
        *,
        debate: bool = False,
        reason: str = "",
        origin: str = "user_direct",
    ) -> Card:
        """Create a read-only Review card of a needs-review card, attached to the root of its tree.

        The first configured model reviews; only `debate` selects the second one.
        """
        target = self.get_card(target_id)
        if target is None:
            raise ValueError(f"card {target_id} not found")
        if target.status != CardStatus.NEEDS_REVIEW:
            raise ValueError(f"card {target_id} is not ready for review")
        if review.mode == "off":
            raise ValueError("review.mode is off")
        if debate and len(review.models) < 2:
            raise ValueError("a 2nd Model Debate needs a second model in review.models")
        if not review.models:
            raise ValueError("review.models is empty")
        commit = target.evidence.commit_sha if target.evidence is not None else ""
        checkout = target.active_checkout_path or target.workspace_dir
        source = " | ".join(
            part
            for part in (
                f"branch: {target.title}",
                f"commit: {commit}" if commit else "",
                f"checkout: {checkout}" if checkout else "",
            )
            if part
        )
        desc = f"Read-only review of {target.id}. Review its branch/PR/commit/checkout. {source}"
        if reason:
            desc += f"\nTrigger: {reason}"
        if debate:
            desc += "\nSecond-model debate: challenge the earlier review findings and report what they missed."
            for prior in self.list_reviews(target.id):
                if prior.evidence is not None:
                    summary = prior.evidence.summary[:UPSTREAM_SLICE_SUMMARY_CHARS]
                    desc += f"\n- {prior.id} (worker-reported, verify): {summary}"
                    if prior.last_output_path:
                        desc += f" | report: {prior.last_output_path}"
        return self.create_card(
            title=f"{'Debate' if debate else 'Deep'} review: {target.title}",
            description=desc,
            workspace_dir=checkout,
            project_id=target.project_id,
            project_prefix=target.project_prefix,
            priority=Priority.DEEP,
            status=CardStatus.RUNNING,
            parent_id=target.parent_id or target.id,
            review_of=target.id,
            preset=target.preset,
            model_override=review.models[1 if debate else 0],
            inject_prompt=review.playbook,
            isolation="ephemeral",
            origin=origin,
            trust=TrustLevel.HIGH if origin == "user_direct" else TrustLevel.MEDIUM,
        )

    def list_reviews(self, target_id: str) -> list[Card]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM cards WHERE review_of = ? ORDER BY created_at ASC, id ASC", (target_id,)
            ).fetchall()
            return [self._row_to_card(r) for r in rows]

    def _require(self, card_id: str) -> Card:
        card = self.get_card(card_id)
        if card is None:
            raise ValueError(f"card {card_id} not found")
        return card

    def get_card(self, card_id: str) -> Card | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
            return self._row_to_card(row) if row is not None else None

    def list_cards(self, include_archived: bool = False) -> list[Card]:
        with self._lock:
            if include_archived:
                rows = self._conn.execute("SELECT * FROM cards ORDER BY created_at ASC, id ASC").fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM cards WHERE status != ? ORDER BY created_at ASC, id ASC",
                    (CardStatus.ARCHIVED.value,),
                ).fetchall()
            return [self._row_to_card(r) for r in rows]

    def list_finished_cards(self) -> list[Card]:
        """Done and archived cards ordered by most recent activity first."""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM cards WHERE status IN (?, ?) ORDER BY {_LAST_ACTIVITY_SQL} DESC, id ASC",
                (CardStatus.DONE.value, CardStatus.ARCHIVED.value),
            ).fetchall()
            return [self._row_to_card(r) for r in rows]

    def list_siblings(self, card_id: str) -> list[Card]:
        with self._lock:
            card = self.get_card(card_id)
            if card is None or card.parent_id is None:
                return []
            rows = self._conn.execute(
                "SELECT * FROM cards WHERE parent_id = ? AND id != ? ORDER BY created_at ASC, id ASC",
                (card.parent_id, card_id),
            ).fetchall()
            return [self._row_to_card(r) for r in rows]

    def update_status(
        self,
        card_id: str,
        new_status: CardStatus,
        *,
        expected_version: int,
    ) -> Card:
        with self._lock:
            now = self.clock.now()
            cur = self._conn.execute(
                """
                UPDATE cards
                SET status = ?, updated_at = ?, status_changed_at = ?, version = version + 1
                WHERE id = ? AND version = ?
                """,
                (new_status.value, now, now, card_id, expected_version),
            )
            if cur.rowcount == 0:
                raise CasConflictError(
                    f"CAS conflict updating card {card_id} (expected_version={expected_version})"
                )
            if new_status == CardStatus.DONE:
                self._unlock_dependents(card_id)
            self._conn.commit()
            return self._require(card_id)

    def append_timeline(
        self,
        card_id: str,
        *,
        kind: str,
        actor: str,
        text: str,
        trust: TrustLevel = TrustLevel.MEDIUM,
    ) -> TimelineEntry:
        with self._lock:
            self._require(card_id)
            now = self.clock.now()
            cur = self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, kind, actor, text, trust.value),
            )
            self._conn.execute("UPDATE cards SET updated_at = ? WHERE id = ?", (now, card_id))
            self._conn.commit()
            assert cur.lastrowid is not None
            return TimelineEntry(
                id=int(cur.lastrowid),
                card_id=card_id,
                ts=now,
                kind=kind,
                actor=actor,
                text=text,
                trust=trust,
            )

    def list_timeline(self, card_id: str) -> list[TimelineEntry]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM timeline WHERE card_id = ? ORDER BY id ASC", (card_id,)
            ).fetchall()
            return [
                TimelineEntry(
                    id=int(r["id"]),
                    card_id=str(r["card_id"]),
                    ts=float(r["ts"]),
                    kind=str(r["kind"]),
                    actor=str(r["actor"]),
                    text=str(r["text"]),
                    trust=TrustLevel(str(r["trust"])),
                )
                for r in rows
            ]

    def _all_deps_settled(self, card_id: str) -> bool:
        row = self._conn.execute(
            """
            SELECT COUNT(*) AS open_cnt
            FROM card_dependencies d
            JOIN cards c ON c.id = d.depends_on_id
            WHERE d.card_id = ? AND c.status NOT IN (?, ?)
            """,
            (card_id, CardStatus.DONE.value, CardStatus.ARCHIVED.value),
        ).fetchone()
        return row is not None and int(row["open_cnt"]) == 0

    def _unlock_dependents(self, completed_card_id: str) -> list[str]:
        rows = self._conn.execute(
            """
            SELECT DISTINCT c.id
            FROM cards c
            JOIN card_dependencies d ON d.card_id = c.id
            WHERE d.depends_on_id = ? AND c.status = ? AND c.blocked_reason = ''
            """,
            (completed_card_id, CardStatus.BLOCKED.value),
        ).fetchall()
        now = self.clock.now()
        unlocked: list[str] = []
        for row in rows:
            dep_id = str(row["id"])
            if not self._all_deps_settled(dep_id):
                continue
            self._conn.execute(
                """
                UPDATE cards
                SET status = ?, dimmed = 0, updated_at = ?, status_changed_at = ?, version = version + 1
                WHERE id = ?
                """,
                (CardStatus.RUNNING.value, now, now, dep_id),
            )
            self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    dep_id,
                    now,
                    "system",
                    "Core",
                    f"Dependency {completed_card_id} reached done; auto-unlocked to running.",
                    TrustLevel.HIGH.value,
                ),
            )
            unlocked.append(dep_id)
        return unlocked

    def _transition(
        self,
        card_id: str,
        status: CardStatus,
        *,
        text: str,
        actor: str = "Core",
        kind: str = "system",
        **columns: str | int | None,
    ) -> Card:
        """Move a card to `status`, update extra columns, and append timeline entry (caller holds `_lock`)."""
        now = self.clock.now()
        extra = "".join(f", {name} = ?" for name in columns)
        self._conn.execute(
            f"UPDATE cards SET status = ?, updated_at = ?, status_changed_at = ?, version = version + 1{extra} "
            "WHERE id = ?",
            (status.value, now, now, *columns.values(), card_id),
        )
        trust = TrustLevel.HIGH if kind == "human" else TrustLevel.MEDIUM
        self._conn.execute(
            "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
            (card_id, now, kind, actor, text, trust.value),
        )
        self._conn.commit()
        return self._require(card_id)

    def submit_evidence(
        self,
        *,
        card_id: str,
        commit_sha: str,
        test_cmd: str,
        exit_code: int,
        summary: str,
        diff_stat: str = "",
        diff_text: str = "",
        decisions: list[DecisionItem] | list[dict[str, Any]] | None = None,
    ) -> Card:
        parsed_decisions = parse_decisions(decisions) if decisions is not None else []
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            card = self.get_card(card_id)
            if card is None:
                self._conn.rollback()
                raise ValueError(f"card {card_id} not found")
            now = self.clock.now()
            all_decisions = list(card.decisions) + parsed_decisions
            sticky_ack = card.decision_ack_required or any(d.needs_human_ack for d in parsed_decisions)
            ev_json = json.dumps(
                {
                    "commit_sha": commit_sha,
                    "test_cmd": test_cmd,
                    "exit_code": exit_code,
                    "summary": summary,
                    "diff_stat": diff_stat,
                    "diff_text": diff_text,
                    "decisions": [d.to_dict() for d in parsed_decisions],
                },
                ensure_ascii=False,
            )
            merging = card.status in MERGE_STATUSES
            can_complete = card.status in (CardStatus.RUNNING, CardStatus.NEEDS_REVIEW)
            unmerged_checkout = card.isolation == "mergeable" and bool(card.active_checkout_path)
            spec = card_type_for(card.inject_prompt, self.config_dir, review_playbook=self._review_playbook)
            gate_green = exit_code == 0 and bool(commit_sha.strip())
            needs_hold = sticky_ack or unmerged_checkout or spec.hold_in_review

            passed = gate_green and can_complete and not card.awaiting_decision and not merging and not needs_hold
            hold_for_review = (
                gate_green and can_complete and not card.awaiting_decision and not merging and needs_hold
            )
            previous_commit_sha = card.evidence.commit_sha if card.evidence is not None else ""
            unchanged_commit_sha = bool(commit_sha.strip()) and commit_sha == previous_commit_sha

            if passed:
                new_status = CardStatus.DONE
            elif hold_for_review:
                new_status = CardStatus.NEEDS_REVIEW
            else:
                new_status = card.status

            self._conn.execute(
                """
                UPDATE cards
                SET status = ?, evidence_json = ?, decisions_json = ?, decision_ack_required = ?,
                    last_exit_code = ?, last_diff_stat = ?,
                    updated_at = ?, status_changed_at = ?, version = version + 1
                WHERE id = ?
                """,
                (
                    new_status.value,
                    ev_json,
                    json.dumps([d.to_dict() for d in all_decisions], ensure_ascii=False),
                    int(sticky_ack),
                    exit_code,
                    diff_stat,
                    now,
                    now if new_status != card.status else card.status_changed_at,
                    card_id,
                ),
            )
            if passed:
                verdict = "PASSED (transitioned to done)"
            elif exit_code == 0 and card.awaiting_decision:
                verdict = "HELD (human decision pending)"
            elif exit_code == 0 and sticky_ack and merging:
                verdict = "HELD (human acknowledgment required during conflict resolution)"
            elif exit_code == 0 and merging:
                verdict = "RECORDED (merge in progress; the Merge Queue completes the card)"
            elif hold_for_review and sticky_ack:
                verdict = "HELD (human acknowledgment required for recorded decisions)"
            elif hold_for_review and unmerged_checkout:
                verdict = "HELD (needs merge into main folder before done)"
            elif hold_for_review:
                verdict = f"HELD ({spec.name} cards require human review)"
            else:
                verdict = f"REJECTED (exit={exit_code}, remains {card.status.value})"

            self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, "ai", "Verifier Gate", f"Evidence {verdict}: {summary}", TrustLevel.MEDIUM.value),
            )
            if unchanged_commit_sha:
                self._conn.execute(
                    "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        card_id,
                        now,
                        "system",
                        "Verifier Gate",
                        f"Unchanged commit_sha re-submitted ({commit_sha})",
                        TrustLevel.MEDIUM.value,
                    ),
                )
            if passed:
                self._unlock_dependents(card_id)
            self._conn.commit()
            return self._require(card_id)

    def force_done(self, card_id: str, *, note: str = "") -> Card:
        with self._lock:
            self._require(card_id)
            now = self.clock.now()
            self._conn.execute(
                """
                UPDATE cards
                SET status = ?, dimmed = 0, feedback_question = NULL, merge_attempt = 0,
                    decision_ack_required = 0, blocked_reason = '',
                    updated_at = ?, status_changed_at = ?, version = version + 1
                WHERE id = ?
                """,
                (CardStatus.DONE.value, now, now, card_id),
            )
            audit_text = f"Human Force Done (unconditional override). {note}".strip()
            self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, "human", "You (Force Done)", audit_text, TrustLevel.HIGH.value),
            )
            self._unlock_dependents(card_id)
            self._conn.commit()
            return self._require(card_id)

    def approve_card(
        self,
        *,
        card_id: str,
        preset: str | None = None,
        inject_prompt: str | None = None,
        isolation: str | None = None,
        comment: str = "",
    ) -> Card:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                card = self._require(card_id)
                new_preset = preset or card.preset
                raw_prompt = inject_prompt or card.inject_prompt
                new_description = card.description
                if not is_playbook_path(card.inject_prompt) and card.inject_prompt.strip():
                    legacy_text = card.inject_prompt.strip()
                    if legacy_text not in new_description:
                        new_description = (
                            f"{new_description}\n\n{legacy_text}".strip()
                            if new_description.strip()
                            else legacy_text
                        )
                if is_playbook_path(raw_prompt):
                    new_prompt = raw_prompt
                else:
                    new_prompt = DEFAULT_PLAYBOOK
                    if raw_prompt.strip() and raw_prompt.strip() not in new_description:
                        new_description = (
                            f"{new_description}\n\n{raw_prompt.strip()}".strip()
                            if new_description.strip()
                            else raw_prompt.strip()
                        )
                new_isolation = normalize_isolation(isolation) if isolation else card.isolation
                next_status = self._start_status_locked(card.depends_on_ids)
                now = self.clock.now()
                self._conn.execute(
                    """
                    UPDATE cards
                    SET status = ?, preset = ?, inject_prompt = ?, description = ?, isolation = ?,
                        blocked_reason = '', updated_at = ?, status_changed_at = ?, version = version + 1
                    WHERE id = ?
                    """,
                    (
                        next_status.value,
                        new_preset,
                        new_prompt,
                        new_description,
                        new_isolation,
                        now,
                        now,
                        card_id,
                    ),
                )
                note = f"Approved ({new_preset} · {new_prompt} · {new_isolation})."
                if comment.strip():
                    note += f" Note: {comment.strip()}"
                self._conn.execute(
                    "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                    (card_id, now, "human", "You (Approve)", note, TrustLevel.HIGH.value),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            return self._require(card_id)

    def reject_card(self, card_id: str, *, comment: str = "") -> Card:
        with self._lock:
            self._require(card_id)
            reason = f"Rejected by human. {comment.strip()}".strip()
            return self._transition(
                card_id,
                CardStatus.BLOCKED,
                text=reason,
                actor="You (Reject)",
                kind="human",
                blocked_reason=reason,
            )

    def mark_needs_review(
        self,
        *,
        card_id: str,
        commit_sha: str,
        test_cmd: str,
        summary: str,
        output_path: str = "",
        diff_stat: str = "",
    ) -> Card:
        with self._lock:
            card = self._require(card_id)
            now = self.clock.now()
            existing = card.evidence
            if existing is not None and existing.exit_code == 0 and existing.commit_sha:
                ev_json = json.dumps(
                    {
                        "commit_sha": existing.commit_sha,
                        "test_cmd": existing.test_cmd,
                        "exit_code": existing.exit_code,
                        "summary": existing.summary,
                        "diff_stat": existing.diff_stat or diff_stat,
                        "diff_text": existing.diff_text,
                        "decisions": [d.to_dict() for d in existing.decisions],
                    },
                    ensure_ascii=False,
                )
                effective_diff_stat = existing.diff_stat or diff_stat
            else:
                ev_json = json.dumps(
                    {
                        "commit_sha": commit_sha,
                        "test_cmd": test_cmd,
                        "exit_code": 0,
                        "summary": summary,
                        "diff_stat": diff_stat,
                        "diff_text": "",
                        "decisions": [],
                    },
                    ensure_ascii=False,
                )
                effective_diff_stat = diff_stat

            next_status = CardStatus.BLOCKED if card.awaiting_decision else CardStatus.NEEDS_REVIEW
            self._conn.execute(
                """
                UPDATE cards
                SET status = ?, evidence_json = ?, last_exit_code = 0, last_diff_stat = ?,
                    last_output_path = ?, updated_at = ?, status_changed_at = ?, version = version + 1
                WHERE id = ?
                """,
                (
                    next_status.value,
                    ev_json,
                    effective_diff_stat,
                    output_path or card.last_output_path,
                    now,
                    now if next_status != card.status else card.status_changed_at,
                    card_id,
                ),
            )
            label = "Turn finished while awaiting decision" if card.awaiting_decision else "Turn finished (needs review)"
            self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, "ai", "Worker", f"{label}: {summary}", TrustLevel.MEDIUM.value),
            )
            self._conn.commit()
            return self._require(card_id)

    def hold_for_check(self, card_id: str) -> Card:
        """Hold a card in running while post-turn check_cmd executes so Merge & Done cannot race it."""
        with self._lock:
            return self._transition(
                card_id, CardStatus.RUNNING, text="Post-turn check running.", actor="Check Gate", kind="ai"
            )

    def mark_check_failed(self, card_id: str, *, check_cmd: str, check_exit: int, report: str) -> Card:
        """Turn card evidence red when post-turn check_cmd fails so Merge & Done is refused."""
        with self._lock:
            card = self._require(card_id)
            columns: dict[str, str | int | None] = {"last_exit_code": check_exit}
            if card.evidence is not None:
                red = replace(card.evidence, exit_code=check_exit, test_cmd=check_cmd)
                columns["evidence_json"] = json.dumps(asdict(red), ensure_ascii=False)
            return self._transition(
                card_id, CardStatus.NEEDS_REVIEW, text=report, actor="Check Gate", kind="ai", **columns
            )

    def set_active_workspace(self, card_id: str, *, checkout_path: str, provider: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE cards SET active_checkout_path = ?, active_provider = ? WHERE id = ?",
                (checkout_path, provider, card_id),
            )
            self._conn.commit()

    def clear_active_workspace(self, card_id: str) -> None:
        self.set_active_workspace(card_id, checkout_path="", provider="")

    def set_output_path(self, card_id: str, output_path: str) -> None:
        with self._lock:
            now = self.clock.now()
            self._conn.execute(
                "UPDATE cards SET last_output_path = ?, updated_at = ? WHERE id = ?",
                (output_path, now, card_id),
            )
            self._conn.commit()

    def block_card(self, card_id: str, *, reason: str) -> Card:
        with self._lock:
            self._require(card_id)
            clean_reason = reason.strip() or "Blocked by human"
            return self._transition(
                card_id,
                CardStatus.BLOCKED,
                text=f"Blocked: {clean_reason}",
                actor="You (Block)",
                kind="human",
                dimmed=0,
                blocked_reason=clean_reason,
            )

    def unblock_card(self, card_id: str, *, note: str) -> Card:
        with self._lock:
            card = self._require(card_id)
            clean_note = note.strip() or "Continue"
            resolving = bool(card.merge_conflicts)
            target_status = CardStatus.RESOLVING_CONFLICT if resolving else CardStatus.RUNNING
            extra: dict[str, str | int | None] = {
                "dimmed": 0,
                "blocked_reason": "",
                "feedback_question": None,
                "last_exit_code": None,
            }
            if resolving:
                extra["evidence_json"] = None
            return self._transition(
                card_id,
                target_status,
                text=clean_note,
                actor="You (Unblock)",
                kind="human",
                **extra,
            )

    def start_worker_run(
        self,
        *,
        card_id: str,
        preset: str,
        inject_prompt: str,
        isolation: str,
        provider: str = "",
        pid: int | None = None,
    ) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(attempt_no), 0) AS max_no FROM worker_runs WHERE card_id = ?",
                (card_id,),
            ).fetchone()
            attempt_no = int(row["max_no"]) + 1
            attempt_id = f"attempt-{attempt_no}-{uuid.uuid4().hex[:6]}"
            now = self.clock.now()
            self._conn.execute(
                """
                INSERT INTO worker_runs (
                    attempt_id, card_id, attempt_no, pid, preset, inject_prompt, isolation, provider,
                    started_at, outcome
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running')
                """,
                (attempt_id, card_id, attempt_no, pid, preset, inject_prompt, isolation, provider, now),
            )
            self._conn.commit()
            return attempt_id

    def update_worker_run_pid(self, attempt_id: str, pid: int | None) -> None:
        with self._lock:
            self._conn.execute("UPDATE worker_runs SET pid = ? WHERE attempt_id = ?", (pid, attempt_id))
            self._conn.commit()

    def finish_worker_run(
        self,
        attempt_id: str,
        *,
        exit_code: int | None,
        outcome: str,
        output_path: str = "",
        stderr_path: str = "",
    ) -> None:
        with self._lock:
            now = self.clock.now()
            self._conn.execute(
                """
                UPDATE worker_runs
                SET finished_at = ?, exit_code = ?, outcome = ?, output_path = ?, stderr_path = ?
                WHERE attempt_id = ?
                """,
                (now, exit_code, outcome, output_path, stderr_path, attempt_id),
            )
            self._conn.commit()

    def list_worker_runs(self, card_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if card_id is None:
                rows = self._conn.execute("SELECT * FROM worker_runs ORDER BY started_at ASC").fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM worker_runs WHERE card_id = ? ORDER BY attempt_no ASC",
                    (card_id,),
                ).fetchall()
            return [dict(r) for r in rows]

    def reconcile_orphaned_runs(self) -> int:
        """On server startup, move orphaned running cards to blocked and close unfinished runs."""
        with self._lock:
            now = self.clock.now()
            # A running card without an unfinished run is still queued; the scheduler picks it up.
            orphan_cards = self._conn.execute(
                "SELECT id, status FROM cards WHERE status IN (?, ?) OR (status = ? AND id IN "
                "(SELECT card_id FROM worker_runs WHERE finished_at IS NULL))",
                (CardStatus.MERGING.value, CardStatus.RESOLVING_CONFLICT.value, CardStatus.RUNNING.value),
            ).fetchall()
            cur = self._conn.execute(
                "UPDATE worker_runs SET finished_at = ?, outcome = 'orphaned' WHERE finished_at IS NULL",
                (now,),
            )
            for row in orphan_cards:
                cid = str(row["id"])
                prev_status = CardStatus(str(row["status"]))
                if prev_status in MERGE_STATUSES:
                    self._conn.execute(
                        """
                        UPDATE cards
                        SET status = ?, merge_attempt = 0, updated_at = ?, status_changed_at = ?, version = version + 1
                        WHERE id = ?
                        """,
                        (CardStatus.NEEDS_REVIEW.value, now, now, cid),
                    )
                    msg = "Interrupted merge returned to needs_review on server restart."
                else:
                    self._conn.execute(
                        """
                        UPDATE cards
                        SET status = ?, blocked_reason = ?, updated_at = ?, status_changed_at = ?, version = version + 1
                        WHERE id = ?
                        """,
                        (CardStatus.BLOCKED.value, "Server restarted while worker was active.", now, now, cid),
                    )
                    msg = "Orphaned active run recovered to blocked on server restart."
                self._conn.execute(
                    "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                    (cid, now, "system", "Core (Startup Reconcile)", msg, TrustLevel.HIGH.value),
                )
            self._conn.commit()
            return max(cur.rowcount, len(orphan_cards))

    def run_maintenance(self, settings: RuntimeSettings | None = None) -> dict[str, int]:
        """Archive stale Done cards (>72h) and dim stale Blocked cards (>48h, NEVER delete)."""
        done_hours = settings.done_archive_after_hours if settings else DEFAULT_DONE_ARCHIVE_HOURS
        blocked_hours = settings.blocked_dim_after_hours if settings else DEFAULT_BLOCKED_DIM_HOURS
        with self._lock:
            now = self.clock.now()
            done_cutoff = now - (done_hours * SECONDS_PER_HOUR)
            blocked_cutoff = now - (blocked_hours * SECONDS_PER_HOUR)
            cur_done = self._conn.execute(
                f"""
                UPDATE cards
                SET status = ?, updated_at = ?, status_changed_at = ?, version = version + 1
                WHERE status = ? AND {_LAST_ACTIVITY_SQL} <= ?
                """,
                (CardStatus.ARCHIVED.value, now, now, CardStatus.DONE.value, done_cutoff),
            )
            cur_blk = self._conn.execute(
                """
                UPDATE cards
                SET dimmed = 1, updated_at = ?, version = version + 1
                WHERE status = ? AND dimmed = 0 AND status_changed_at <= ?
                """,
                (now, CardStatus.BLOCKED.value, blocked_cutoff),
            )
            self._conn.commit()
            return {"archived_done": cur_done.rowcount, "dimmed_blocked": cur_blk.rowcount}

    def record_attempt_failure(
        self,
        card_id: str,
        *,
        exit_code: int,
        stderr_tail: str,
        diff_stat: str = "",
        output_path: str = "",
        mark_blocked: bool = True,
    ) -> None:
        with self._lock:
            now = self.clock.now()
            first_line = stderr_tail.splitlines()[0] if stderr_tail else f"exit={exit_code}"
            reason = f"Worker failed (exit={exit_code}): {first_line[:180]}"
            if mark_blocked:
                self._conn.execute(
                    """
                    UPDATE cards
                    SET status = ?, blocked_reason = ?, last_exit_code = ?, last_stderr_tail = ?,
                        last_diff_stat = ?, last_output_path = ?,
                        updated_at = ?, status_changed_at = ?, version = version + 1
                    WHERE id = ?
                    """,
                    (
                        CardStatus.BLOCKED.value,
                        reason,
                        exit_code,
                        stderr_tail,
                        diff_stat,
                        output_path,
                        now,
                        now,
                        card_id,
                    ),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE cards
                    SET last_exit_code = ?, last_stderr_tail = ?, last_diff_stat = ?,
                        last_output_path = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (exit_code, stderr_tail, diff_stat, output_path, now, card_id),
                )
            self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, "system", "Worker Exit", reason, TrustLevel.MEDIUM.value),
            )
            self._conn.commit()

    def respawn_card(
        self,
        *,
        card_id: str,
        new_preset: str | None = None,
        reset_workspace: bool = False,
        handoff: HandoffBrief | None = None,
    ) -> Card:
        with self._lock:
            card = self._require(card_id)
            now = self.clock.now()
            target_preset = new_preset or card.preset
            self._conn.execute(
                """
                UPDATE cards
                SET status = ?, dimmed = 0, preset = ?, blocked_reason = '', feedback_question = NULL,
                    merge_attempt = 0, last_exit_code = NULL,
                    updated_at = ?, status_changed_at = ?, version = version + 1
                WHERE id = ?
                """,
                (CardStatus.RUNNING.value, target_preset, now, now, card_id),
            )
            ws_txt = "reset workspace" if reset_workspace else "preserved workspace (default)"
            text = f"Respawned ({card.preset} -> {target_preset}, {ws_txt})."
            if handoff:
                text += f" Handoff brief injected ({len(handoff.render_prompt())} chars)."
            self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, "system", "Core (Respawn Handoff)", text, TrustLevel.HIGH.value),
            )
            self._conn.commit()
            return self._require(card_id)

    def request_feedback(self, card_id: str, question: str) -> Card:
        """Pause the card in Blocked until a human answers; the active checkout is kept."""
        with self._lock:
            current = self._require(card_id)
            if current.status in (CardStatus.AWAITING_APPROVAL, CardStatus.DONE, CardStatus.ARCHIVED):
                raise ValueError(f"card {card_id} is {current.status.value}; it has no worker to pause")
            if not question.strip():
                raise ValueError("question must not be empty")
            return self._transition(
                card_id,
                CardStatus.BLOCKED,
                text=question,
                actor="Worker (Request Decision)",
                kind="feedback_req",
                feedback_question=question,
                blocked_reason=question,
                dimmed=0,
            )

    def begin_merge(self, card_id: str) -> Card:
        """Human asks to merge a reviewed card; its verify gates must not be failing."""
        with self._lock:
            card = self._require(card_id)
            if card.status == CardStatus.DONE:
                raise ValueError(f"card {card_id} is already done")
            if card.status != CardStatus.NEEDS_REVIEW:
                raise ValueError(f"card {card_id} is {card.status.value}; only reviewed cards can be merged")
            if card.evidence is not None and card.evidence.exit_code != 0:
                raise ValueError(f"card {card_id} has failing verify gates (exit={card.evidence.exit_code})")
            return self._transition(
                card_id,
                CardStatus.MERGING,
                text="Merge & Done: queued for merge.",
                actor="You (Merge & Done)",
                kind="human",
                merge_attempt=0,
                merge_conflicts="[]",
                decision_ack_required=0,
            )

    def begin_resolution(self, card_id: str, *, attempt: int, preset: str) -> Card | None:
        """Start a conflict-resolution turn; None if a human took the card out of the merge."""
        with self._lock:
            if self._require(card_id).status not in MERGE_STATUSES:
                return None
            return self._transition(
                card_id,
                CardStatus.RESOLVING_CONFLICT,
                text=f"Auto-resolving merge conflict (attempt {attempt}/{MERGE_RESOLVE_ATTEMPTS}, preset={preset}).",
                actor="Merge Queue",
                merge_attempt=attempt,
                preset=preset,
                evidence_json=None,
            )

    def requeue_merge(self, card_id: str) -> Card:
        with self._lock:
            card = self._require(card_id)
            if card.status == CardStatus.DONE:
                raise ValueError(f"card {card_id} is already done")
            if card.status not in (CardStatus.NEEDS_REVIEW, CardStatus.RESOLVING_CONFLICT):
                raise ValueError(f"card {card_id} is {card.status.value}; cannot requeue merge")
            return self._transition(
                card_id,
                CardStatus.MERGING,
                text="Conflicts resolved and gates passed; merging again.",
                actor="Merge Queue",
            )

    def record_merge_failure(
        self, card_id: str, reason: str, conflicts: list[MergeConflict] | None = None
    ) -> None:
        with self._lock:
            card = self._require(card_id)
            known = {c.path: c for c in card.merge_conflicts}
            for conflict in conflicts or []:
                known.setdefault(conflict.path, conflict)
            self._conn.execute(
                "UPDATE cards SET last_stderr_tail = ?, merge_conflicts = ? WHERE id = ?",
                (reason, json.dumps([asdict(c) for c in known.values()]), card_id),
            )
            paths = dict.fromkeys(c.path for c in conflicts or [])
            detail = f" [{', '.join(paths)}]" if paths else ""
            self.append_timeline(card_id, kind="system", actor="Merge Queue", text=f"{reason}{detail}")

    def complete_merge(self, card_id: str, *, base_dir: str, paths: list[str]) -> Card:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            now = self.clock.now()
            for path in paths:
                self._conn.execute(
                    "INSERT OR REPLACE INTO merged_paths (base_dir, path, card_id, ts) VALUES (?, ?, ?, ?)",
                    (base_dir, path, card_id, now),
                )
            text = f"Merged {len(paths)} path(s) into {base_dir}."
            card = self._require(card_id)
            if card.status != CardStatus.MERGING:
                self._conn.execute(
                    "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                    (card_id, now, "system", "Merge Queue", text, TrustLevel.MEDIUM.value),
                )
                self._conn.commit()
                return self._require(card_id)
            self._conn.execute(
                """
                UPDATE cards
                SET status = ?, updated_at = ?, status_changed_at = ?, version = version + 1,
                    merge_attempt = 0, merge_conflicts = '[]'
                WHERE id = ?
                """,
                (CardStatus.DONE.value, now, now, card_id),
            )
            self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, "system", "Merge Queue", text, TrustLevel.MEDIUM.value),
            )
            self._unlock_dependents(card_id)
            self._conn.commit()
            return self._require(card_id)

    def abort_merge(self, card_id: str, reason: str) -> None:
        with self._lock:
            if self._require(card_id).status in MERGE_STATUSES:
                self._transition(
                    card_id,
                    CardStatus.NEEDS_REVIEW,
                    text=f"Merge stopped: {reason}",
                    actor="Merge Queue",
                    merge_attempt=0,
                )

    def merged_by(self, base_dir: str, paths: list[str]) -> list[str]:
        with self._lock:
            found: dict[str, None] = {}
            for path in paths:
                row = self._conn.execute(
                    "SELECT card_id FROM merged_paths WHERE base_dir = ? AND path = ?", (base_dir, path)
                ).fetchone()
                if row:
                    found[str(row["card_id"])] = None
            return list(found)

    def export_plain_text(self, out_dir: Path | str) -> list[Path]:
        """Export human-readable Markdown cards + JSONL audit log."""
        return export_board(self, out_dir)
