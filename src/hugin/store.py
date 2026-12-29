"""SQLite WAL durable store for Hugin board state, CAS updates, overlaps, and maintenance."""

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

from hugin.config import RuntimeSettings
from hugin.models import (
    DEFAULT_PLAYBOOK,
    MERGE_RESOLVE_ATTEMPTS,
    MERGE_STATUSES,
    AttemptHandoff,
    Card,
    CardStatus,
    DecisionItem,
    Evidence,
    MergeConflict,
    Priority,
    Project,
    TimelineEntry,
    TrustLevel,
    is_playbook_path,
    parse_decisions,
)

SECONDS_PER_HOUR = 3600.0
DEFAULT_DONE_ARCHIVE_HOURS = 72.0
DEFAULT_BLOCKED_DIM_HOURS = 48.0
# When a card was last active: a status change, a card update, or a timeline entry (some do not bump updated_at).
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


_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    prefix TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS project_sequences (
    project_id TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE,
    last_number INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS cards (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    priority TEXT NOT NULL,
    lane TEXT NOT NULL,
    status TEXT NOT NULL,
    parent_id TEXT REFERENCES cards(id),
    depends_on_id TEXT REFERENCES cards(id),
    dimmed INTEGER NOT NULL DEFAULT 0,
    preset TEXT NOT NULL,
    recommended_preset TEXT NOT NULL,
    inject_prompt TEXT NOT NULL,
    recommended_prompt TEXT NOT NULL,
    isolation TEXT NOT NULL,
    recommended_isolation TEXT NOT NULL,
    route_matched TEXT NOT NULL,
    origin TEXT NOT NULL,
    trust TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    status_changed_at REAL NOT NULL,
    approved_sha TEXT,
    session_id TEXT NOT NULL,
    evidence_json TEXT,
    feedback_question TEXT,
    last_exit_code INTEGER,
    last_stderr_tail TEXT NOT NULL DEFAULT '',
    last_diff_stat TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    workspace_dir TEXT NOT NULL DEFAULT '',
    blocked_reason TEXT NOT NULL DEFAULT '',
    last_output_path TEXT NOT NULL DEFAULT '',
    active_checkout_path TEXT NOT NULL DEFAULT '',
    active_provider TEXT NOT NULL DEFAULT '',
    project_id TEXT NOT NULL DEFAULT 'default',
    project_prefix TEXT NOT NULL DEFAULT 'HUG',
    merge_attempt INTEGER NOT NULL DEFAULT 0,
    merge_conflicts TEXT NOT NULL DEFAULT '[]',
    decisions_json TEXT NOT NULL DEFAULT '[]',
    decision_ack_required INTEGER NOT NULL DEFAULT 0,
    review_round INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS card_dependencies (
    card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    depends_on_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    PRIMARY KEY (card_id, depends_on_id)
);

-- The card that last merged each path, to name the other side of a later conflict.
CREATE TABLE IF NOT EXISTS merged_paths (
    base_dir TEXT NOT NULL,
    path TEXT NOT NULL,
    card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    ts REAL NOT NULL,
    PRIMARY KEY (base_dir, path)
);

CREATE TABLE IF NOT EXISTS worker_runs (
    attempt_id TEXT PRIMARY KEY,
    card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    attempt_no INTEGER NOT NULL,
    pid INTEGER,
    preset TEXT NOT NULL,
    inject_prompt TEXT NOT NULL,
    isolation TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL,
    finished_at REAL,
    exit_code INTEGER,
    outcome TEXT NOT NULL DEFAULT 'running',
    output_path TEXT NOT NULL DEFAULT '',
    stderr_path TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS timeline (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL,
    text TEXT NOT NULL,
    trust TEXT NOT NULL DEFAULT 'medium'
);

CREATE TABLE IF NOT EXISTS decision_overrides (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    ts REAL NOT NULL,
    changes TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS active_paths (
    card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    PRIMARY KEY (card_id, path)
);

CREATE TABLE IF NOT EXISTS overlap_resolutions (
    card_a TEXT NOT NULL,
    card_b TEXT NOT NULL,
    resolution TEXT NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (card_a, card_b)
);
"""


class BoardStore:
    def __init__(
        self,
        db_path: Path | str,
        clock: Clock | None = None,
        *,
        project_id: str | None = None,
        project: str | None = None,
        project_key: str | None = None,
        project_prefix: str | None = None,
        prefix: str | None = None,
        card_prefix: str | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.clock: Clock = clock or WallClock()
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._migrate_columns()

        default_project_id = project_id or project or project_key or "default"
        default_prefix = project_prefix or prefix or card_prefix or "HUG"
        self.project_id = self._normalize_project_id(default_project_id)
        self.project_prefix = self._normalize_project_prefix(default_prefix)
        self._initialize_project_registry()
        self._conn.commit()

    def _migrate_columns(self) -> None:
        existing = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(cards)").fetchall()}
        migrations = {
            "description": "TEXT NOT NULL DEFAULT ''",
            "workspace_dir": "TEXT NOT NULL DEFAULT ''",
            "blocked_reason": "TEXT NOT NULL DEFAULT ''",
            "last_output_path": "TEXT NOT NULL DEFAULT ''",
            "active_checkout_path": "TEXT NOT NULL DEFAULT ''",
            "active_provider": "TEXT NOT NULL DEFAULT ''",
            "project_id": "TEXT NOT NULL DEFAULT 'default'",
            "project_prefix": "TEXT NOT NULL DEFAULT 'HUG'",
            "merge_attempt": "INTEGER NOT NULL DEFAULT 0",
            "merge_conflicts": "TEXT NOT NULL DEFAULT '[]'",
            "decisions_json": "TEXT NOT NULL DEFAULT '[]'",
            "decision_ack_required": "INTEGER NOT NULL DEFAULT 0",
            "review_round": "INTEGER NOT NULL DEFAULT 0",
        }
        for col, spec in migrations.items():
            if col not in existing:
                self._conn.execute(f"ALTER TABLE cards ADD COLUMN {col} {spec}")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS card_dependencies (
                card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                depends_on_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
                PRIMARY KEY (card_id, depends_on_id)
            )
            """
        )
        # Backfill legacy single-column dependencies into card_dependencies (idempotent).
        self._conn.execute(
            """
            INSERT OR IGNORE INTO card_dependencies (card_id, depends_on_id)
            SELECT id, depends_on_id FROM cards
            WHERE depends_on_id IS NOT NULL AND depends_on_id != ''
            """
        )

    @staticmethod
    def _normalize_project_id(project_id: str) -> str:
        value = project_id.strip()
        if not value or not _PROJECT_ID_RE.fullmatch(value):
            raise ValueError(f"invalid project_id {project_id!r}")
        return value

    @staticmethod
    def _normalize_project_prefix(prefix: str) -> str:
        value = prefix.strip().upper()
        if not value or not _PROJECT_PREFIX_RE.fullmatch(value):
            raise ValueError(f"invalid project prefix {prefix!r}")
        return value

    def _ensure_project(self, project_id: str, prefix: str, name: str = "") -> None:
        project_id = self._normalize_project_id(project_id)
        prefix = self._normalize_project_prefix(prefix)
        existing = self._conn.execute("SELECT id, prefix FROM projects WHERE id = ?", (project_id,)).fetchone()
        if existing is not None:
            if str(existing["prefix"]) != prefix:
                raise ValueError(
                    f"project {project_id!r} uses prefix {existing['prefix']!r}, not {prefix!r}"
                )
            return
        prefix_owner = self._conn.execute("SELECT id FROM projects WHERE prefix = ?", (prefix,)).fetchone()
        if prefix_owner is not None:
            raise ValueError(f"project prefix {prefix!r} is already used by project {prefix_owner['id']!r}")
        self._conn.execute(
            "INSERT INTO projects (id, prefix, name, created_at) VALUES (?, ?, ?, ?)",
            (project_id, prefix, name, self.clock.now()),
        )
        self._conn.execute(
            "INSERT INTO project_sequences (project_id, last_number) VALUES (?, 0)",
            (project_id,),
        )

    def _initialize_project_registry(self) -> None:
        with self._lock:
            self._ensure_project(self.project_id, self.project_prefix)

            cards = self._conn.execute("SELECT id, project_id, project_prefix FROM cards").fetchall()
            for row in cards:
                card_id = str(row["id"])
                project_id = str(row["project_id"] or "default")
                project_prefix = str(row["project_prefix"] or "HUG")

                match = re.match(r"^([A-Z][A-Z0-9]{0,15})-(\d+(?:\.\d+)?)$", card_id)
                if match:
                    inferred_prefix = match.group(1)
                    if project_id == "default" and project_prefix == "HUG" and inferred_prefix != "HUG":
                        project_id = inferred_prefix.lower()
                        project_prefix = inferred_prefix
                        self._conn.execute(
                            "UPDATE cards SET project_id = ?, project_prefix = ? WHERE id = ?",
                            (project_id, project_prefix, card_id),
                        )

                if project_prefix:
                    try:
                        self._ensure_project(project_id, project_prefix)
                    except ValueError:
                        continue

            projects = self._conn.execute("SELECT id, prefix FROM projects").fetchall()
            for project in projects:
                prefix = str(project["prefix"])
                exact = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
                maximum = 0
                for row in self._conn.execute(
                    "SELECT id FROM cards WHERE project_id = ?", (str(project["id"]),)
                ).fetchall():
                    match = exact.fullmatch(str(row["id"]))
                    if match:
                        maximum = max(maximum, int(match.group(1)))
                self._conn.execute(
                    "UPDATE project_sequences SET last_number = ? WHERE project_id = ?",
                    (maximum, str(project["id"])),
                )

    def create_project(self, project_id: str, prefix: str, name: str = "") -> Project:
        with self._lock:
            self._ensure_project(project_id, prefix, name)
            row = self._conn.execute("SELECT id, prefix, name, created_at FROM projects WHERE id = ?", (project_id,)).fetchone()
            self._conn.commit()
            if row is None:
                raise ValueError(f"project {project_id!r} was not created")
            return Project(
                id=str(row["id"]),
                prefix=str(row["prefix"]),
                name=str(row["name"]),
                created_at=float(row["created_at"]),
            )

    def get_project(self, project_id: str) -> Project | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, prefix, name, created_at FROM projects WHERE id = ?",
                (self._normalize_project_id(project_id),),
            ).fetchone()
            return (
                Project(
                    id=str(row["id"]),
                    prefix=str(row["prefix"]),
                    name=str(row["name"]),
                    created_at=float(row["created_at"]),
                )
                if row
                else None
            )

    def list_projects(self) -> list[Project]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, prefix, name, created_at FROM projects ORDER BY created_at, id"
            ).fetchall()
            return [
                Project(
                    id=str(row["id"]),
                    prefix=str(row["prefix"]),
                    name=str(row["name"]),
                    created_at=float(row["created_at"]),
                )
                for row in rows
            ]

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _get_dependency_ids(self, card_id: str, fallback: str | None = None) -> list[str]:
        rows = self._conn.execute(
            "SELECT depends_on_id FROM card_dependencies WHERE card_id = ? ORDER BY rowid ASC",
            (card_id,),
        ).fetchall()
        ids = [str(r["depends_on_id"]) for r in rows]
        if not ids and fallback:
            return [fallback]
        return ids

    def _row_to_card(self, row: sqlite3.Row) -> Card:
        ev_raw = row["evidence_json"]
        evidence = None
        if ev_raw:
            d = json.loads(ev_raw)
            evidence = Evidence(
                commit_sha=d["commit_sha"],
                test_cmd=d["test_cmd"],
                exit_code=int(d["exit_code"]),
                summary=d["summary"],
                diff_stat=d.get("diff_stat", ""),
                diff_text=d.get("diff_text", ""),
                decisions=parse_decisions(d.get("decisions", [])),
            )
        dep_ids = self._get_dependency_ids(str(row["id"]), row["depends_on_id"])
        raw_decisions = row["decisions_json"] if "decisions_json" in row.keys() else "[]"
        decisions = parse_decisions(json.loads(raw_decisions or "[]"))
        ack_req = bool(row["decision_ack_required"]) if "decision_ack_required" in row.keys() else False
        return Card(
            id=row["id"],
            title=row["title"],
            priority=Priority(row["priority"]),
            lane=row["lane"],
            status=CardStatus(row["status"]),
            parent_id=row["parent_id"],
            depends_on_id=row["depends_on_id"],
            dimmed=bool(row["dimmed"]),
            preset=row["preset"],
            recommended_preset=row["recommended_preset"],
            inject_prompt=row["inject_prompt"],
            recommended_prompt=row["recommended_prompt"],
            isolation=row["isolation"],
            recommended_isolation=row["recommended_isolation"],
            route_matched=row["route_matched"],
            origin=row["origin"],
            trust=TrustLevel(row["trust"]),
            version=int(row["version"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            status_changed_at=float(row["status_changed_at"]),
            approved_sha=row["approved_sha"],
            session_id=row["session_id"],
            evidence=evidence,
            feedback_question=row["feedback_question"],
            last_exit_code=row["last_exit_code"],
            last_stderr_tail=row["last_stderr_tail"] or "",
            last_diff_stat=row["last_diff_stat"] or "",
            description=row["description"] or "",
            workspace_dir=row["workspace_dir"] or "",
            blocked_reason=row["blocked_reason"] or "",
            last_output_path=row["last_output_path"] or "",
            active_checkout_path=row["active_checkout_path"] or "",
            active_provider=row["active_provider"] or "",
            project_id=row["project_id"] or "default",
            project_prefix=row["project_prefix"] or "HUG",
            merge_attempt=int(row["merge_attempt"]),
            merge_conflicts=[MergeConflict(**c) for c in json.loads(row["merge_conflicts"])],
            depends_on_ids=dep_ids,
            decisions=decisions,
            decision_ack_required=ack_req,
            review_round=int(row["review_round"]),
        )

    def _next_card_id(self, project_id: str, prefix: str) -> str:
        row = self._conn.execute(
            "SELECT last_number FROM project_sequences WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        idx = int(row["last_number"] or 0) + 1 if row else 1
        while self._conn.execute("SELECT 1 FROM cards WHERE id = ?", (f"{prefix}-{idx}",)).fetchone():
            idx += 1
        self._conn.execute(
            "UPDATE project_sequences SET last_number = ? WHERE project_id = ?",
            (idx, project_id),
        )
        return f"{prefix}-{idx}"

    @staticmethod
    def _normalize_dep_ids(
        depends_on_id: str | None = None,
        depends_on_ids: list[str] | tuple[str, ...] | None = None,
    ) -> list[str]:
        if depends_on_id is not None and depends_on_ids is not None:
            raise ValueError("pass either depends_on_id or depends_on_ids, not both")
        raw = list(depends_on_ids) if depends_on_ids is not None else ([depends_on_id] if depends_on_id else [])
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in raw:
            dep = str(item).strip()
            if not dep:
                continue
            if dep in seen:
                raise ValueError(f"duplicate dependency id: {dep}")
            seen.add(dep)
            cleaned.append(dep)
        return cleaned

    def create_card(
        self,
        *,
        title: str,
        description: str = "",
        workspace_dir: str = "",
        card_id: str | None = None,
        project_id: str | None = None,
        project: str | None = None,
        project_key: str | None = None,
        project_prefix: str | None = None,
        prefix: str | None = None,
        card_prefix: str | None = None,
        priority: Priority = Priority.P1,
        lane: str = "standard",
        status: CardStatus | None = CardStatus.AWAITING_APPROVAL,
        parent_id: str | None = None,
        depends_on_id: str | None = None,
        depends_on_ids: list[str] | tuple[str, ...] | None = None,
        auto_start: bool = False,
        preset: str = "standard",
        recommended_preset: str | None = None,
        inject_prompt: str = "prompts/implement.md",
        recommended_prompt: str | None = None,
        isolation: str = "ovnfs_mergeable",
        recommended_isolation: str | None = None,
        route_matched: str = "default",
        origin: str = "user_direct",
        trust: TrustLevel = TrustLevel.HIGH,
    ) -> Card:
        dep_list = self._normalize_dep_ids(depends_on_id, depends_on_ids)
        first_dep = dep_list[0] if dep_list else None
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            if parent_id is not None:
                parent = self.get_card(parent_id)
                if parent is None:
                    self._conn.rollback()
                    raise ValueError(f"parent card {parent_id} not found")
                if parent.parent_id is not None:
                    self._conn.rollback()
                    raise ValueError("Hugin enforces strictly 1-level subtasks (no 2-level nesting)")
                if not workspace_dir and parent.workspace_dir:
                    workspace_dir = parent.workspace_dir
                card_project_id = parent.project_id
                card_project_prefix = parent.project_prefix
                if project_id is not None or project is not None or project_key is not None:
                    requested_project = project_id or project or project_key
                    if requested_project and self._normalize_project_id(requested_project) != card_project_id:
                        raise ValueError("subtasks must belong to the parent project's sequence")
                if project_prefix is not None or prefix is not None or card_prefix is not None:
                    requested_prefix = project_prefix or prefix or card_prefix
                    if requested_prefix and self._normalize_project_prefix(requested_prefix) != card_project_prefix:
                        raise ValueError("subtasks must use the parent project's prefix")
            else:
                card_project_id = self._normalize_project_id(project_id or project or project_key or self.project_id)
                requested_prefix = project_prefix or prefix or card_prefix
                if requested_prefix is not None:
                    card_project_prefix = self._normalize_project_prefix(requested_prefix)
                else:
                    existing_project = self._conn.execute(
                        "SELECT prefix FROM projects WHERE id = ?",
                        (card_project_id,),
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
                    self._conn.rollback()
                    raise ValueError(f"card {cid} cannot depend on itself")
                if parent_id is not None and dep == parent_id:
                    self._conn.rollback()
                    raise ValueError(f"card {cid} cannot depend on its own parent {parent_id}")
                if self.get_card(dep) is None:
                    self._conn.rollback()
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
                    id, title, description, workspace_dir, priority, lane, status, parent_id, depends_on_id, dimmed,
                    preset, recommended_preset, inject_prompt, recommended_prompt,
                    isolation, recommended_isolation, route_matched, origin, trust,
                    version, created_at, updated_at, status_changed_at, session_id,
                    project_id, project_prefix
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    title,
                    description,
                    workspace_dir,
                    priority.value,
                    lane,
                    resolved_status.value,
                    parent_id,
                    first_dep,
                    preset,
                    recommended_preset or preset,
                    inject_prompt,
                    recommended_prompt or inject_prompt,
                    isolation,
                    recommended_isolation or isolation,
                    route_matched,
                    origin,
                    trust.value,
                    now,
                    now,
                    now,
                    sess_id,
                    card_project_id,
                    card_project_prefix,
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
                    sequence = self._conn.execute(
                        "SELECT last_number FROM project_sequences WHERE project_id = ?",
                        (card_project_id,),
                    ).fetchone()
                    current_number = int(sequence["last_number"] or 0) if sequence else 0
                    if explicit_number > current_number:
                        self._conn.execute(
                            "UPDATE project_sequences SET last_number = ? WHERE project_id = ?",
                            (explicit_number, card_project_id),
                        )
            self._conn.commit()
            card = self.get_card(cid)
            assert card is not None
            return card

    def get_card(self, card_id: str) -> Card | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
            return self._row_to_card(row) if row else None

    def list_cards(self, include_archived: bool = False) -> list[Card]:
        with self._lock:
            if include_archived:
                rows = self._conn.execute("SELECT * FROM cards ORDER BY created_at DESC").fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM cards WHERE status != ? ORDER BY created_at DESC",
                    (CardStatus.ARCHIVED.value,),
                ).fetchall()
            return [self._row_to_card(r) for r in rows]

    def list_finished_cards(self) -> list[Card]:
        """Done and archived cards, most recently active first."""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM cards WHERE status IN (?, ?) ORDER BY {_LAST_ACTIVITY_SQL} DESC",
                (CardStatus.DONE.value, CardStatus.ARCHIVED.value),
            ).fetchall()
            return [self._row_to_card(r) for r in rows]

    def update_status(
        self, card_id: str, new_status: CardStatus, *, expected_version: int | None = None
    ) -> Card:
        with self._lock:
            now = self.clock.now()
            if expected_version is not None:
                cur = self._conn.execute(
                    """
                    UPDATE cards
                    SET status = ?, updated_at = ?, status_changed_at = ?, version = version + 1
                    WHERE id = ? AND version = ?
                    """,
                    (new_status.value, now, now, card_id, expected_version),
                )
                if cur.rowcount == 0:
                    raise CasConflictError(f"CAS version mismatch updating {card_id} (expected {expected_version})")
            else:
                cur = self._conn.execute(
                    """
                    UPDATE cards
                    SET status = ?, updated_at = ?, status_changed_at = ?, version = version + 1
                    WHERE id = ?
                    """,
                    (new_status.value, now, now, card_id),
                )
                if cur.rowcount == 0:
                    raise ValueError(f"card {card_id} not found")
            self._conn.commit()
            card = self.get_card(card_id)
            assert card is not None
            return card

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
            now = self.clock.now()
            cur = self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, kind, actor, text, trust.value),
            )
            self._conn.execute("UPDATE cards SET updated_at = ? WHERE id = ?", (now, card_id))
            self._conn.commit()
            return TimelineEntry(
                id=int(cur.lastrowid or 0),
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
                    card_id=r["card_id"],
                    ts=float(r["ts"]),
                    kind=r["kind"],
                    actor=r["actor"],
                    text=r["text"],
                    trust=TrustLevel(r["trust"]),
                )
                for r in rows
            ]

    def _all_deps_settled(self, card_id: str) -> bool:
        rows = self._conn.execute(
            """
            SELECT c.status FROM card_dependencies d
            JOIN cards c ON c.id = d.depends_on_id
            WHERE d.card_id = ?
            """,
            (card_id,),
        ).fetchall()
        return all(str(r["status"]) in (CardStatus.DONE.value, CardStatus.ARCHIVED.value) for r in rows)

    def _unlock_dependents(self, completed_card_id: str) -> list[str]:
        now = self.clock.now()
        # A blocked_reason marks a human hold (Block / Reject / Overlap / Takeover), which only the human releases.
        rows = self._conn.execute(
            """
            SELECT DISTINCT c.id FROM cards c
            JOIN card_dependencies d ON d.card_id = c.id
            WHERE d.depends_on_id = ?
              AND c.status = ?
              AND c.blocked_reason = ''
              AND c.feedback_question IS NULL
            """,
            (completed_card_id, CardStatus.BLOCKED.value),
        ).fetchall()
        unlocked: list[str] = []
        for r in rows:
            dep_id = str(r["id"])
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
                (dep_id, now, "system", "Core", f"Auto-unlocked after {completed_card_id} completed.", TrustLevel.HIGH.value),
            )
            unlocked.append(dep_id)
        return unlocked

    def record_decisions(self, card_id: str, decisions: list[DecisionItem] | list[dict[str, Any]]) -> Card:
        """Persist structured tradeoff decisions on a card with sticky human-ack hold."""
        parsed = parse_decisions(decisions)
        with self._lock:
            card = self._require(card_id)
            merged = list(card.decisions) + parsed
            ack_required = card.decision_ack_required or any(d.needs_human_ack for d in parsed)
            self._conn.execute(
                """
                UPDATE cards
                SET decisions_json = ?, decision_ack_required = ?, updated_at = ?, version = version + 1
                WHERE id = ?
                """,
                (json.dumps([d.to_dict() for d in merged], ensure_ascii=False), int(ack_required), self.clock.now(), card_id),
            )
            self._conn.commit()
            return self._require(card_id)

    def has_unfinished_worker_run(self, card_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM worker_runs WHERE card_id = ? AND finished_at IS NULL LIMIT 1",
                (card_id,),
            ).fetchone()
            return row is not None

    def list_siblings(self, card_id: str) -> list[Card]:
        with self._lock:
            card = self.get_card(card_id)
            if card is None or not card.parent_id:
                return []
            rows = self._conn.execute(
                "SELECT * FROM cards WHERE parent_id = ? AND id != ? ORDER BY created_at ASC",
                (card.parent_id, card_id),
            ).fetchall()
            return [self._row_to_card(r) for r in rows]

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
            new_ack = any(d.needs_human_ack for d in parsed_decisions)
            sticky_ack = card.decision_ack_required or new_ack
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
            can_auto_complete_state = card.status in (CardStatus.RUNNING, CardStatus.NEEDS_REVIEW)
            unmerged_checkout = card.isolation == "ovnfs_mergeable" and bool(card.active_checkout_path)
            ephemeral_research = card.isolation == "ovnfs_ephemeral" and card.inject_prompt == "prompts/research.md"
            gate_green = exit_code == 0 and bool(commit_sha.strip())
            passed = (
                gate_green
                and can_auto_complete_state
                and not card.awaiting_decision
                and not merging
                and not sticky_ack
                and not unmerged_checkout
                and not ephemeral_research
            )
            hold_for_review = (
                gate_green
                and not merging
                and not card.awaiting_decision
                and (sticky_ack or unmerged_checkout or ephemeral_research)
                and can_auto_complete_state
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
            elif hold_for_review and ephemeral_research:
                verdict = "HELD (ephemeral research requires human review)"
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
                self._conn.execute("DELETE FROM active_paths WHERE card_id = ?", (card_id,))
                self._unlock_dependents(card_id)
            self._conn.commit()
            updated = self.get_card(card_id)
            assert updated is not None
            return updated

    def force_done(self, card_id: str, *, note: str = "") -> Card:
        with self._lock:
            card = self.get_card(card_id)
            if card is None:
                raise ValueError(f"card {card_id} not found")
            now = self.clock.now()
            self._conn.execute(
                """
                UPDATE cards
                SET status = ?, dimmed = 0, feedback_question = NULL, merge_attempt = 0,
                    decision_ack_required = 0,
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
            self._conn.execute("DELETE FROM active_paths WHERE card_id = ?", (card_id,))
            self._unlock_dependents(card_id)
            self._conn.commit()
            updated = self.get_card(card_id)
            assert updated is not None
            return updated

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
            card = self.get_card(card_id)
            if card is None:
                self._conn.rollback()
                raise ValueError(f"card {card_id} not found")
            now = self.clock.now()
            status = self._start_status_locked(card.depends_on_ids)
            new_preset = preset or card.preset
            new_prompt = inject_prompt or card.inject_prompt
            new_iso = isolation or card.isolation
            description = card.description
            recommended_prompt = card.recommended_prompt
            # Free-form text stored as the playbook is task instructions: keep it in the description.
            if not is_playbook_path(card.inject_prompt):
                description = "\n\n".join(p for p in (description.strip(), card.inject_prompt.strip()) if p)
                if new_prompt == card.inject_prompt:
                    new_prompt = DEFAULT_PLAYBOOK
            if not is_playbook_path(recommended_prompt):
                recommended_prompt = DEFAULT_PLAYBOOK

            changes: list[str] = []
            if new_preset != card.recommended_preset:
                changes.append(f"preset: {card.recommended_preset} -> {new_preset}")
            if new_prompt != recommended_prompt:
                changes.append(f"prompt: {recommended_prompt} -> {new_prompt}")
            if new_iso != card.recommended_isolation:
                changes.append(f"isolation: {card.recommended_isolation} -> {new_iso}")

            self._conn.execute(
                """
                UPDATE cards
                SET status = ?, preset = ?, inject_prompt = ?, isolation = ?, description = ?,
                    updated_at = ?, status_changed_at = ?, version = version + 1
                WHERE id = ?
                """,
                (status.value, new_preset, new_prompt, new_iso, description, now, now, card_id),
            )
            if changes:
                self._conn.execute(
                    "INSERT INTO decision_overrides (card_id, ts, changes) VALUES (?, ?, ?)",
                    (card_id, now, "; ".join(changes)),
                )
            verb = "dispatched" if status == CardStatus.RUNNING else f"queued behind {card.depends_on_id}"
            msg = f"Approved & {verb} ({new_preset} · {new_prompt} · {new_iso})."
            if changes:
                msg += " Overrides: " + "; ".join(changes)
            self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, "human", "You (Approve)", msg, TrustLevel.HIGH.value),
            )
            if comment.strip():
                self._conn.execute(
                    "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                    (card_id, now, "human", "You (trust=high)", comment.strip(), TrustLevel.HIGH.value),
                )
            self._conn.commit()
            updated = self.get_card(card_id)
            assert updated is not None
            return updated

    def reject_card(self, card_id: str, *, comment: str = "") -> Card:
        with self._lock:
            card = self.get_card(card_id)
            if card is None:
                raise ValueError(f"card {card_id} not found")
            now = self.clock.now()
            reason = f"Rejected by human. {comment.strip()}".strip()
            self._conn.execute(
                """
                UPDATE cards
                SET status = ?, blocked_reason = ?, feedback_question = NULL, merge_attempt = 0, updated_at = ?,
                    status_changed_at = ?, version = version + 1
                WHERE id = ?
                """,
                (CardStatus.BLOCKED.value, reason, now, now, card_id),
            )
            text = f"Rejected to Blocked. {comment.strip()}".strip()
            self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, "human", "You (Reject)", text, TrustLevel.HIGH.value),
            )
            self._conn.commit()
            updated = self.get_card(card_id)
            assert updated is not None
            return updated

    def list_overrides(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM decision_overrides ORDER BY id ASC").fetchall()
            return [{"id": int(r["id"]), "card_id": r["card_id"], "ts": float(r["ts"]), "changes": r["changes"]} for r in rows]

    def mark_needs_review(
        self,
        *,
        card_id: str,
        commit_sha: str,
        test_cmd: str,
        summary: str,
        output_path: str = "",
        diff_stat: str = "",
        diff_text: str = "",
    ) -> Card:
        """Transition a completed worker turn to needs_review until human accepts or verifier passes.

        A card with a pending decision request stays blocked; only the turn output is recorded.
        """
        with self._lock:
            card = self.get_card(card_id)
            if card is None:
                raise ValueError(f"card {card_id} not found")
            now = self.clock.now()
            ev_json = json.dumps(
                {
                    "commit_sha": commit_sha,
                    "test_cmd": test_cmd,
                    "exit_code": 0,
                    "summary": summary,
                    "diff_stat": diff_stat,
                    "diff_text": diff_text,
                },
                ensure_ascii=False,
            )
            waiting = card.awaiting_decision
            self._conn.execute(
                """
                UPDATE cards
                SET status = ?, evidence_json = ?, last_exit_code = 0, last_diff_stat = ?,
                    last_output_path = ?, updated_at = ?, status_changed_at = ?, version = version + 1
                WHERE id = ?
                """,
                (
                    (card.status if waiting else CardStatus.NEEDS_REVIEW).value,
                    ev_json,
                    diff_stat,
                    output_path,
                    now,
                    card.status_changed_at if waiting else now,
                    card_id,
                ),
            )
            label = "Paused awaiting your decision" if waiting else "Ready for review"
            self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, "ai", "Worker Output", f"{label}: {summary}", TrustLevel.MEDIUM.value),
            )
            self._conn.commit()
            updated = self.get_card(card_id)
            assert updated is not None
            return updated

    def set_active_workspace(self, card_id: str, *, checkout_path: str, provider: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE cards SET active_checkout_path = ?, active_provider = ?, updated_at = ? WHERE id = ?",
                (checkout_path, provider, self.clock.now(), card_id),
            )
            self._conn.commit()

    def clear_active_workspace(self, card_id: str) -> None:
        """Clear stale checkout metadata without changing card status."""
        with self._lock:
            self._conn.execute(
                "UPDATE cards SET active_checkout_path = ?, active_provider = ?, updated_at = ? WHERE id = ?",
                ("", "", self.clock.now(), card_id),
            )
            self._conn.commit()

    def set_output_path(self, card_id: str, output_path: str) -> None:
        """Attach a persisted report to a card without changing its state."""
        with self._lock:
            self._conn.execute(
                "UPDATE cards SET last_output_path = ?, updated_at = ? WHERE id = ?",
                (output_path, self.clock.now(), card_id),
            )
            self._conn.commit()

    def block_card(self, card_id: str, *, reason: str) -> Card:
        """Human moves a card into Blocked with an explicit reason; worker is stopped until unblocked."""
        with self._lock:
            card = self.get_card(card_id)
            if card is None:
                raise ValueError(f"card {card_id} not found")
            now = self.clock.now()
            clean_reason = reason.strip() or "Blocked by human"
            self._conn.execute(
                """
                UPDATE cards
                SET status = ?, blocked_reason = ?, feedback_question = NULL, dimmed = 0,
                    updated_at = ?, status_changed_at = ?, version = version + 1
                WHERE id = ?
                """,
                (CardStatus.BLOCKED.value, clean_reason, now, now, card_id),
            )
            self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, "human", "You (Blocked)", f"Blocked: {clean_reason}", TrustLevel.HIGH.value),
            )
            self._conn.commit()
            updated = self.get_card(card_id)
            assert updated is not None
            return updated

    def unblock_card(self, card_id: str, *, note: str) -> Card:
        """Human unblocks a Blocked card with new input so the worker resumes from its session.

        Answering a question asked during conflict resolution grants one more resolution turn.
        """
        with self._lock:
            card = self.get_card(card_id)
            if card is None:
                raise ValueError(f"card {card_id} not found")
            now = self.clock.now()
            clean_note = note.strip() or "Unblocked by human"
            resume_merge = bool(card.feedback_question) and card.merge_attempt > 0
            self._conn.execute(
                """
                UPDATE cards
                SET status = ?, blocked_reason = '', feedback_question = NULL, dimmed = 0, merge_attempt = ?,
                    review_round = 0, updated_at = ?, status_changed_at = ?, version = version + 1
                WHERE id = ?
                """,
                (
                    (CardStatus.RESOLVING_CONFLICT if resume_merge else CardStatus.RUNNING).value,
                    MERGE_RESOLVE_ATTEMPTS if resume_merge else 0,
                    now,
                    now,
                    card_id,
                ),
            )
            if resume_merge:
                # The merge is gated on evidence from the turn about to start, not an earlier one.
                self._conn.execute("UPDATE cards SET evidence_json = NULL WHERE id = ?", (card_id,))
            self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, "human", "You (Unblock)", clean_note, TrustLevel.HIGH.value),
            )
            self._conn.commit()
            updated = self.get_card(card_id)
            assert updated is not None
            return updated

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
        """Insert a worker_runs row on attempt start for crash recovery and long-term metrics."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(attempt_no), 0) AS m FROM worker_runs WHERE card_id = ?", (card_id,)
            ).fetchone()
            attempt_no = int(row["m"]) + 1 if row else 1
            attempt_id = f"{card_id}-a{attempt_no}-{uuid.uuid4().hex[:6]}"
            self._conn.execute(
                """
                INSERT INTO worker_runs (
                    attempt_id, card_id, attempt_no, pid, preset, inject_prompt,
                    isolation, provider, started_at, outcome
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running')
                """,
                (attempt_id, card_id, attempt_no, pid, preset, inject_prompt, isolation, provider, self.clock.now()),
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
            self._conn.execute(
                """
                UPDATE worker_runs
                SET finished_at = ?, exit_code = ?, outcome = ?, output_path = ?, stderr_path = ?
                WHERE attempt_id = ?
                """,
                (self.clock.now(), exit_code, outcome, output_path, stderr_path, attempt_id),
            )
            self._conn.commit()

    def list_worker_runs(self, card_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if card_id is not None:
                rows = self._conn.execute(
                    "SELECT * FROM worker_runs WHERE card_id = ? ORDER BY attempt_no ASC", (card_id,)
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM worker_runs ORDER BY started_at DESC").fetchall()
            return [dict(r) for r in rows]

    def reconcile_orphaned_runs(self) -> int:
        """On server startup, mark stale running cards/runs from a previous crashed server as failed."""
        with self._lock:
            now = self.clock.now()
            self._conn.execute(
                """
                UPDATE worker_runs
                SET finished_at = ?, outcome = 'orphaned_on_restart'
                WHERE finished_at IS NULL
                """,
                (now,),
            )
            cur = self._conn.execute(
                """
                UPDATE cards
                SET status = ?, updated_at = ?, status_changed_at = ?, version = version + 1
                WHERE status = ?
                """,
                (CardStatus.FAILED.value, now, now, CardStatus.RUNNING.value),
            )
            # Never write to the main folder unprompted after a restart: the human merges again.
            interrupted = self._conn.execute(
                "SELECT id FROM cards WHERE status IN (?, ?)", tuple(s.value for s in MERGE_STATUSES)
            ).fetchall()
            for row in interrupted:
                self.abort_merge(str(row["id"]), "server restarted")
            self._conn.commit()
            return cur.rowcount

    def run_maintenance(self, settings: RuntimeSettings | None = None) -> dict[str, int]:
        """Dim stale Blocked cards (NEVER delete); archive Done cards idle for the configured window."""
        dim_seconds = (settings.blocked_dim_after_hours if settings else DEFAULT_BLOCKED_DIM_HOURS) * SECONDS_PER_HOUR
        arch_seconds = (settings.done_archive_after_hours if settings else DEFAULT_DONE_ARCHIVE_HOURS) * SECONDS_PER_HOUR
        with self._lock:
            now = self.clock.now()
            cur_dim = self._conn.execute(
                """
                UPDATE cards
                SET dimmed = 1, updated_at = ?
                WHERE status = ? AND dimmed = 0 AND (? - status_changed_at) >= ?
                """,
                (now, CardStatus.BLOCKED.value, now, dim_seconds),
            )
            cur_arch = self._conn.execute(
                f"""
                UPDATE cards
                SET status = ?, updated_at = ?, status_changed_at = ?, version = version + 1
                WHERE status = ? AND (? - {_LAST_ACTIVITY_SQL}) >= ?
                """,
                (CardStatus.ARCHIVED.value, now, now, CardStatus.DONE.value, now, arch_seconds),
            )
            self._conn.commit()
            return {"dimmed_blocked": cur_dim.rowcount, "archived_done": cur_arch.rowcount}

    def wake_blocked_card(self, card_id: str, *, reason: str) -> Card:
        with self._lock:
            card = self.get_card(card_id)
            if card is None:
                raise ValueError(f"card {card_id} not found")
            now = self.clock.now()
            self._conn.execute(
                """
                UPDATE cards
                SET status = ?, dimmed = 0, updated_at = ?, status_changed_at = ?, version = version + 1
                WHERE id = ?
                """,
                (CardStatus.RUNNING.value, now, now, card_id),
            )
            self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, "system", "Wake Event", reason, TrustLevel.MEDIUM.value),
            )
            self._conn.commit()
            updated = self.get_card(card_id)
            assert updated is not None
            return updated

    def declare_active_paths(self, card_id: str, paths: list[str]) -> list[dict[str, Any]]:
        with self._lock:
            for p in paths:
                self._conn.execute(
                    "INSERT OR IGNORE INTO active_paths (card_id, path) VALUES (?, ?)", (card_id, p)
                )
            rows = self._conn.execute(
                """
                SELECT a.card_id AS other_id, a.path AS path
                FROM active_paths a
                JOIN cards c ON c.id = a.card_id
                WHERE a.card_id != ? AND c.status IN (?, ?, ?) AND a.path IN (
                    SELECT path FROM active_paths WHERE card_id = ?
                )
                """,
                (card_id, CardStatus.RUNNING.value, *(s.value for s in MERGE_STATUSES), card_id),
            ).fetchall()
            grouped: dict[str, list[str]] = {}
            for r in rows:
                grouped.setdefault(str(r["other_id"]), []).append(str(r["path"]))
            overlaps = [
                {"card_a": card_id, "card_b": other_id, "paths": sorted(ps)}
                for other_id, ps in grouped.items()
            ]
            if overlaps:
                now = self.clock.now()
                for ov in overlaps:
                    msg = f"⚡ Active path overlap with {ov['card_b']}: {', '.join(ov['paths'])}"
                    self._conn.execute(
                        "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                        (card_id, now, "overlap", "Overlap Guard", msg, TrustLevel.HIGH.value),
                    )
            self._conn.commit()
            return overlaps

    def get_overlap_for_card(self, card_id: str) -> dict[str, Any] | None:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT a.card_id AS other_id, a.path AS path
                FROM active_paths a
                JOIN cards c ON c.id = a.card_id
                WHERE a.card_id != ? AND c.status IN (?, ?, ?, ?) AND a.path IN (
                    SELECT path FROM active_paths WHERE card_id = ?
                )
                """,
                (
                    card_id,
                    CardStatus.RUNNING.value,
                    CardStatus.BLOCKED.value,
                    *(s.value for s in MERGE_STATUSES),
                    card_id,
                ),
            ).fetchall()
            if not rows:
                return None
            other_id = str(rows[0]["other_id"])
            paths = sorted({str(r["path"]) for r in rows if str(r["other_id"]) == other_id})
            pair = tuple(sorted((card_id, other_id)))
            res_row = self._conn.execute(
                "SELECT resolution FROM overlap_resolutions WHERE card_a = ? AND card_b = ?",
                pair,
            ).fetchone()
            return {
                "other_card": other_id,
                "paths": paths,
                "resolved": str(res_row["resolution"]) if res_row else None,
            }

    def resolve_overlap(self, *, card_id: str, other_card_id: str, pause_other: bool) -> None:
        with self._lock:
            now = self.clock.now()
            pair = tuple(sorted((card_id, other_card_id)))
            resolution = f"Paused {other_card_id} until {card_id} merges" if pause_other else "Continue parallel"
            self._conn.execute(
                "INSERT OR REPLACE INTO overlap_resolutions (card_a, card_b, resolution, ts) VALUES (?, ?, ?, ?)",
                (pair[0], pair[1], resolution, now),
            )
            if pause_other:
                self._conn.execute(
                    """
                    UPDATE cards
                    SET status = ?, blocked_reason = ?, updated_at = ?, status_changed_at = ?, version = version + 1
                    WHERE id = ?
                    """,
                    (
                        CardStatus.BLOCKED.value,
                        f"Paused waiting for {card_id} overlap resolution.",
                        now,
                        now,
                        other_card_id,
                    ),
                )
                self._conn.execute(
                    "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                    (other_card_id, now, "human", "You (Overlap)", f"Paused waiting for {card_id} to merge.", TrustLevel.HIGH.value),
                )
            self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, "human", "You (Overlap)", resolution, TrustLevel.HIGH.value),
            )
            self._conn.commit()

    def record_attempt_failure(
        self,
        card_id: str,
        *,
        exit_code: int,
        stderr_tail: str,
        diff_stat: str = "",
        output_path: str = "",
        mark_failed: bool = True,
    ) -> None:
        with self._lock:
            now = self.clock.now()
            if mark_failed:
                self._conn.execute(
                    """
                    UPDATE cards
                    SET status = ?, last_exit_code = ?, last_stderr_tail = ?, last_diff_stat = ?,
                        last_output_path = ?, updated_at = ?, status_changed_at = ?, version = version + 1
                    WHERE id = ?
                    """,
                    (CardStatus.FAILED.value, exit_code, stderr_tail, diff_stat, output_path, now, now, card_id),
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
            first_line = stderr_tail.splitlines()[0] if stderr_tail else ""
            self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, "system", "Worker Exit", f"Attempt failed (exit={exit_code}): {first_line}", TrustLevel.MEDIUM.value),
            )
            self._conn.commit()

    def respawn_card(
        self,
        *,
        card_id: str,
        new_preset: str | None = None,
        reset_ovnfs: bool = False,
        handoff: AttemptHandoff | None = None,
    ) -> Card:
        with self._lock:
            card = self.get_card(card_id)
            if card is None:
                raise ValueError(f"card {card_id} not found")
            now = self.clock.now()
            target_preset = new_preset or card.preset
            self._conn.execute(
                """
                UPDATE cards
                SET status = ?, dimmed = 0, preset = ?, blocked_reason = '', feedback_question = NULL,
                    merge_attempt = 0, review_round = 0,
                    updated_at = ?, status_changed_at = ?, version = version + 1
                WHERE id = ?
                """,
                (CardStatus.RUNNING.value, target_preset, now, now, card_id),
            )
            ovnfs_txt = "reset ovnfs" if reset_ovnfs else "preserved ovnfs (default)"
            text = f"Respawned ({card.preset} -> {target_preset}, {ovnfs_txt})."
            if handoff:
                text += f" Handoff brief injected ({len(handoff.render_prompt())} chars)."
            self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, "system", "Core (Respawn Handoff)", text, TrustLevel.HIGH.value),
            )
            self._conn.commit()
            updated = self.get_card(card_id)
            assert updated is not None
            return updated

    def bind_approval_sha(self, card_id: str, commit_sha: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE cards SET approved_sha = ? WHERE id = ?", (commit_sha, card_id))
            self._conn.commit()

    def verify_approval_sha(self, card_id: str, current_head_sha: str) -> bool:
        card = self.get_card(card_id)
        if card is None or not card.approved_sha:
            return False
        return card.approved_sha == current_head_sha

    def request_feedback(self, card_id: str, question: str) -> Card:
        """Pause the card in Blocked until a human answers; the active checkout is kept."""
        with self._lock:
            current = self.get_card(card_id)
            if current is None:
                raise ValueError(f"card {card_id} not found")
            if current.status in (CardStatus.AWAITING_APPROVAL, CardStatus.DONE, CardStatus.ARCHIVED):
                raise ValueError(f"card {card_id} is {current.status.value}; it has no worker to pause")
            if not question.strip():
                raise ValueError("question must not be empty")
            now = self.clock.now()
            self._conn.execute(
                """
                UPDATE cards
                SET status = ?, feedback_question = ?, blocked_reason = ?, dimmed = 0,
                    updated_at = ?, status_changed_at = ?, version = version + 1
                WHERE id = ?
                """,
                (CardStatus.BLOCKED.value, question, question, now, now, card_id),
            )
            self._conn.execute(
                "INSERT INTO timeline (card_id, ts, kind, actor, text, trust) VALUES (?, ?, ?, ?, ?, ?)",
                (card_id, now, "feedback_req", "Worker (Request Decision)", question, TrustLevel.MEDIUM.value),
            )
            self._conn.commit()
            card = self.get_card(card_id)
            assert card is not None
            return card

    def _start_status_locked(self, dep_ids: list[str]) -> CardStatus:
        if not dep_ids:
            return CardStatus.RUNNING
        for dep_id in dep_ids:
            dependency = self.get_card(dep_id)
            if dependency is None:
                raise ValueError(f"dependency card {dep_id} not found")
            if dependency.status not in (CardStatus.DONE, CardStatus.ARCHIVED):
                return CardStatus.BLOCKED
        return CardStatus.RUNNING

    def start_status(
        self,
        depends_on_id: str | None = None,
        *,
        depends_on_ids: list[str] | tuple[str, ...] | None = None,
    ) -> CardStatus:
        """Status of a card cleared to start: Blocked (auto-unlocked later) while any dependency is open."""
        dep_list = self._normalize_dep_ids(depends_on_id, depends_on_ids)
        with self._lock:
            return self._start_status_locked(dep_list)

    def _require(self, card_id: str) -> Card:
        card = self.get_card(card_id)
        if card is None:
            raise ValueError(f"card {card_id} not found")
        return card

    def _transition(
        self,
        card_id: str,
        status: CardStatus,
        *,
        text: str,
        actor: str = "Merge Queue",
        kind: str = "system",
        **columns: str | int | None,
    ) -> Card:
        """Move a card to `status`, set extra card columns, and record why (caller holds `_lock`)."""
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

    def hold_for_review_gate(self, card_id: str) -> Card:
        """Take back a card the worker already moved to Needs Review while the gate checks its turn."""
        with self._lock:
            return self._transition(
                card_id, CardStatus.RUNNING, text="Review gate running.", actor="Review Gate", kind="ai"
            )

    def begin_review_round(self, card_id: str, report: str) -> Card:
        """Count one automatic fix turn and keep the card running for it."""
        with self._lock:
            return self._transition(
                card_id,
                CardStatus.RUNNING,
                text=report,
                actor="Review Gate",
                kind="ai",
                review_round=self._require(card_id).review_round + 1,
            )

    def settle_review(self, card_id: str, report: str, *, check_cmd: str = "", check_exit: int = 0) -> Card:
        """Hand a gated card to the human; a failed check turns its evidence red, which blocks merging."""
        with self._lock:
            evidence = self._require(card_id).evidence
            columns: dict[str, str | int | None] = {}
            if check_exit and evidence is not None:
                red = replace(evidence, exit_code=check_exit, test_cmd=check_cmd)
                columns = {"evidence_json": json.dumps(asdict(red), ensure_ascii=False), "last_exit_code": check_exit}
            return self._transition(
                card_id, CardStatus.NEEDS_REVIEW, text=report, actor="Review Gate", kind="ai", **columns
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
            return self._transition(card_id, CardStatus.MERGING, text="Conflicts resolved and gates passed; merging again.")

    def record_merge_failure(
        self, card_id: str, reason: str, conflicts: list[MergeConflict] | None = None
    ) -> None:
        """Remember why a merge or resolution turn failed, accumulating the paths that conflicted."""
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
        """Record what reached the main folder and complete the card unless a human intervened."""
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
            self._conn.execute("DELETE FROM active_paths WHERE card_id = ?", (card_id,))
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
        """Hand a card the Merge Queue cannot process back to the human."""
        with self._lock:
            if self._require(card_id).status in MERGE_STATUSES:
                self._transition(
                    card_id, CardStatus.NEEDS_REVIEW, text=f"Merge stopped: {reason}", merge_attempt=0
                )

    def merged_by(self, base_dir: str, paths: list[str]) -> list[str]:
        """Cards that last merged any of `paths` into `base_dir`."""
        with self._lock:
            found: dict[str, None] = {}
            for path in paths:
                row = self._conn.execute(
                    "SELECT card_id FROM merged_paths WHERE base_dir = ? AND path = ?", (base_dir, path)
                ).fetchone()
                if row:
                    found[str(row["card_id"])] = None
            return list(found)

    def clear_feedback(self, card_id: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE cards SET feedback_question = NULL WHERE id = ?", (card_id,))
            self._conn.commit()

    def export_plain_text(self, out_dir: Path | str) -> list[Path]:
        """Export human-readable Markdown cards + JSONL audit log."""
        out = Path(out_dir)
        cards_dir = out / "cards"
        cards_dir.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        all_events: list[dict[str, Any]] = []
        for card in self.list_cards(include_archived=True):
            entries = self.list_timeline(card.id)
            md_lines = [
                f"# {card.id}: {card.title}",
                "",
                f"- **Status**: `{card.status.value}`",
                f"- **Priority**: `{card.priority.value}` | **Lane**: `{card.lane}`",
                f"- **Preset**: `{card.preset}` | **Prompt**: `{card.inject_prompt}` | **Isolation**: `{card.isolation}`",
                f"- **Origin**: `{card.origin}` (`trust={card.trust.value}`)",
                "",
                "## Timeline",
            ]
            for e in entries:
                md_lines.append(f"- [{e.kind}] **{e.actor}** (`trust={e.trust.value}`): {e.text}")
                all_events.append(e.to_dict())
            p = cards_dir / f"{card.id}.md"
            p.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
            written.append(p)
        jsonl_path = out / "events.jsonl"
        jsonl_path.write_text(
            "\n".join(json.dumps(ev, ensure_ascii=False) for ev in all_events) + ("\n" if all_events else ""),
            encoding="utf-8",
        )
        written.append(jsonl_path)
        return written
