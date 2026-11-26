"""SQLite persistence and database initialization."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.environ.get("RULES_DB", PROJECT_ROOT / "rules.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS regions (
    code TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    default_allowed INTEGER NOT NULL CHECK (default_allowed IN (0, 1)),
    default_revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS publications (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    name_revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS publication_regions (
    publication_id TEXT NOT NULL REFERENCES publications(id) ON DELETE CASCADE,
    region_code TEXT NOT NULL REFERENCES regions(code) ON DELETE RESTRICT,
    choice TEXT NOT NULL CHECK (choice IN ('allow', 'stop', 'inherit')),
    choice_revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (publication_id, region_code)
);

CREATE TABLE IF NOT EXISTS edit_credentials (
    token_hash TEXT PRIMARY KEY,
    publication_id TEXT NOT NULL REFERENCES publications(id) ON DELETE CASCADE,
    reader_id TEXT NOT NULL,
    snapshot_name TEXT NOT NULL,
    snapshot_name_revision INTEGER NOT NULL,
    snapshot_values_json TEXT NOT NULL,
    snapshot_raw_choices_json TEXT NOT NULL,
    snapshot_choice_revisions_json TEXT NOT NULL,
    snapshot_default_revisions_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_edit_credentials_publication
    ON edit_credentials(publication_id, reader_id);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        DB_PATH,
        timeout=10,
        isolation_level=None,  # explicit BEGIN IMMEDIATE / COMMIT
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def init_db(seed_demo: bool = True) -> None:
    """Create tables and optionally seed the small demo dataset."""
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        if seed_demo:
            _seed_demo(conn)
    finally:
        conn.close()


def _seed_demo(conn: sqlite3.Connection) -> None:
    ts = now_iso()
    regions = [
        ("CN", "中国区", 1),
        ("US", "美国区", 0),
        ("EU", "欧盟区", 1),
    ]
    for code, display_name, allowed in regions:
        conn.execute(
            """
            INSERT OR IGNORE INTO regions
                (code, display_name, default_allowed, default_revision,
                 created_at, updated_at)
            VALUES (?, ?, ?, 1, ?, ?)
            """,
            (code, display_name, int(allowed), ts, ts),
        )

    conn.execute(
        """
        INSERT OR IGNORE INTO publications (id, name, name_revision, created_at, updated_at)
        VALUES ('demo', '示例周刊', 1, ?, ?)
        """,
        (ts, ts),
    )

    codes = [row["code"] for row in conn.execute("SELECT code FROM regions ORDER BY code")]
    for code in codes:
        conn.execute(
            """
            INSERT OR IGNORE INTO publication_regions
                (publication_id, region_code, choice, choice_revision, created_at, updated_at)
            VALUES ('demo', ?, 'inherit', 1, ?, ?)
            """,
            (code, ts, ts),
        )
