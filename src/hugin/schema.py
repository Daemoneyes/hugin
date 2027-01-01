"""SQLite schema definition and forward-only migrations for Hugin."""

from __future__ import annotations

import sqlite3

from hugin.models import LEGACY_ISOLATION_MAP

SCHEMA_SQL = """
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
    status TEXT NOT NULL,
    parent_id TEXT REFERENCES cards(id),
    dimmed INTEGER NOT NULL DEFAULT 0,
    preset TEXT NOT NULL,
    model_override TEXT NOT NULL DEFAULT '',
    inject_prompt TEXT NOT NULL,
    isolation TEXT NOT NULL,
    origin TEXT NOT NULL,
    trust TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    status_changed_at REAL NOT NULL,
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
    review_of TEXT REFERENCES cards(id)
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
"""


_LEGACY_DROPPED_COLS = frozenset(
    {
        "lane",
        "recommended_preset",
        "recommended_prompt",
        "recommended_isolation",
        "route_matched",
        "approved_sha",
        "review_round",
        "depends_on_id",
    }
)
_CURRENT_CARD_COLS = (
    "id",
    "title",
    "priority",
    "status",
    "parent_id",
    "dimmed",
    "preset",
    "model_override",
    "inject_prompt",
    "isolation",
    "origin",
    "trust",
    "version",
    "created_at",
    "updated_at",
    "status_changed_at",
    "session_id",
    "evidence_json",
    "feedback_question",
    "last_exit_code",
    "last_stderr_tail",
    "last_diff_stat",
    "description",
    "workspace_dir",
    "blocked_reason",
    "last_output_path",
    "active_checkout_path",
    "active_provider",
    "project_id",
    "project_prefix",
    "merge_attempt",
    "merge_conflicts",
    "decisions_json",
    "decision_ack_required",
    "review_of",
)


def _rebuild_legacy_cards_table(conn: sqlite3.Connection) -> None:
    """Rebuild `cards` without removed legacy NOT NULL columns while preserving rows and child FKs.

    Creates `cards_new`, copies rows, drops `cards`, and renames `cards_new` -> `cards` so SQLite
    never rewrites foreign-key targets in `timeline` / `card_dependencies` / `worker_runs`.
    """
    col_list = ", ".join(_CURRENT_CARD_COLS)
    start = SCHEMA_SQL.index("CREATE TABLE IF NOT EXISTS cards (")
    end = SCHEMA_SQL.index(");", start) + 2
    create_new_sql = SCHEMA_SQL[start:end].replace("CREATE TABLE IF NOT EXISTS cards (", "CREATE TABLE cards_new (", 1)
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DROP TABLE IF EXISTS cards_new")
        conn.execute(create_new_sql)
        conn.execute(f"INSERT INTO cards_new ({col_list}) SELECT {col_list} FROM cards")
        conn.execute("DROP TABLE cards")
        conn.execute("ALTER TABLE cards_new RENAME TO cards")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def migrate_schema(conn: sqlite3.Connection) -> None:
    """Apply additive column migrations, rebuild legacy tables, and normalize legacy values."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(cards)").fetchall()}
    additions = [
        ("model_override", "TEXT NOT NULL DEFAULT ''"),
        ("evidence_json", "TEXT"),
        ("feedback_question", "TEXT"),
        ("last_exit_code", "INTEGER"),
        ("last_stderr_tail", "TEXT NOT NULL DEFAULT ''"),
        ("last_diff_stat", "TEXT NOT NULL DEFAULT ''"),
        ("description", "TEXT NOT NULL DEFAULT ''"),
        ("workspace_dir", "TEXT NOT NULL DEFAULT ''"),
        ("blocked_reason", "TEXT NOT NULL DEFAULT ''"),
        ("last_output_path", "TEXT NOT NULL DEFAULT ''"),
        ("active_checkout_path", "TEXT NOT NULL DEFAULT ''"),
        ("active_provider", "TEXT NOT NULL DEFAULT ''"),
        ("project_id", "TEXT NOT NULL DEFAULT 'default'"),
        ("project_prefix", "TEXT NOT NULL DEFAULT 'HUG'"),
        ("merge_attempt", "INTEGER NOT NULL DEFAULT 0"),
        ("merge_conflicts", "TEXT NOT NULL DEFAULT '[]'"),
        ("decisions_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("decision_ack_required", "INTEGER NOT NULL DEFAULT 0"),
        ("review_of", "TEXT REFERENCES cards(id)"),
    ]
    for col, spec in additions:
        if col not in cols:
            conn.execute(f"ALTER TABLE cards ADD COLUMN {col} {spec}")

    # Backfill legacy single depends_on_id column into card_dependencies when present.
    if "depends_on_id" in cols:
        conn.execute(
            """
            INSERT OR IGNORE INTO card_dependencies (card_id, depends_on_id)
            SELECT id, depends_on_id FROM cards
            WHERE depends_on_id IS NOT NULL AND depends_on_id != ''
            """
        )

    # Normalize legacy isolation names to semantic names.
    for old_iso, new_iso in LEGACY_ISOLATION_MAP.items():
        conn.execute("UPDATE cards SET isolation = ? WHERE isolation = ?", (new_iso, old_iso))

    # Migrate legacy `failed` status into `blocked` with an explicit reason.
    conn.execute(
        """
        UPDATE cards
        SET status = 'blocked',
            blocked_reason = CASE
                WHEN blocked_reason != '' THEN blocked_reason
                WHEN last_stderr_tail != '' THEN 'Worker failed: ' || substr(last_stderr_tail, 1, 200)
                ELSE 'Worker failed'
            END
        WHERE status = 'failed'
        """
    )

    if cols & _LEGACY_DROPPED_COLS:
        conn.commit()
        _rebuild_legacy_cards_table(conn)

    run_cols = {row[1] for row in conn.execute("PRAGMA table_info(worker_runs)").fetchall()}
    if "provider" not in run_cols:
        conn.execute("ALTER TABLE worker_runs ADD COLUMN provider TEXT NOT NULL DEFAULT ''")
