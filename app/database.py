"""SQLite persistence and database initialization."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.environ.get("RULES_DB", PROJECT_ROOT / "rules.db"))


def get_db_path() -> Path:
    """Resolve the database path per connection.

    Reading RULES_DB here (instead of only at import time) keeps test
    modules isolated even when another test module imported ``app`` first.
    """
    return Path(os.environ.get("RULES_DB", str(DB_PATH)))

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

-- ---------- Replenishment orders / issue inventory ----------

CREATE TABLE IF NOT EXISTS issues (
    id TEXT PRIMARY KEY,
    publication_id TEXT NOT NULL REFERENCES publications(id) ON DELETE RESTRICT,
    label TEXT NOT NULL DEFAULT '',
    -- Total units ever recorded via stock-in. 可订 = total - reserved - shipped.
    total_units INTEGER NOT NULL DEFAULT 0 CHECK (total_units >= 0),
    reserved_units INTEGER NOT NULL DEFAULT 0 CHECK (reserved_units >= 0),
    shipped_units INTEGER NOT NULL DEFAULT 0 CHECK (shipped_units >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS replenishment_orders (
    order_no TEXT PRIMARY KEY,
    region_code TEXT NOT NULL REFERENCES regions(code) ON DELETE RESTRICT,
    request_hash TEXT NOT NULL,
    request_json TEXT NOT NULL,
    -- reserved: order accepted, stock reserved, shipment not yet rule-accepted
    -- accepted:  first shipment passed the rule re-check and was handed to
    --            carrier processing; carrier verdict still pending/unknown
    -- shipped / canceled: terminal, stock books fully settled
    status TEXT NOT NULL CHECK (
        status IN ('reserved', 'accepted', 'shipped', 'canceled')
    ),
    cancel_kind TEXT CHECK (cancel_kind IN ('direct', 'carrier')),
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0, 1)),
    -- idle | ship_pending | cancel_pending | shipped | canceled
    carrier_state TEXT NOT NULL DEFAULT 'idle',
    waybill_no TEXT,
    rule_check_json TEXT,
    last_carrier_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    accepted_at TEXT,
    finalized_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_waybill
    ON replenishment_orders(waybill_no) WHERE waybill_no IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_orders_status ON replenishment_orders(status);

CREATE TABLE IF NOT EXISTS order_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no TEXT NOT NULL
        REFERENCES replenishment_orders(order_no) ON DELETE CASCADE,
    issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE RESTRICT,
    publication_id TEXT NOT NULL REFERENCES publications(id) ON DELETE RESTRICT,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    UNIQUE(order_no, issue_id)
);

-- Append-only inventory ledger. idem_key makes every stock movement
-- exactly-once even if finalization/recovery runs more than once.
CREATE TABLE IF NOT EXISTS stock_movements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    idem_key TEXT NOT NULL UNIQUE,
    issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE RESTRICT,
    delta_total INTEGER NOT NULL DEFAULT 0,
    delta_reserved INTEGER NOT NULL DEFAULT 0,
    delta_shipped INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL,
    ref_order_no TEXT,
    created_at TEXT NOT NULL
);

-- Used only by the zero-setup embedded carrier gateway. The standalone HTTP
-- mock carrier (carrier_server.py) keeps its own separate SQLite file.
CREATE TABLE IF NOT EXISTS carrier_decisions (
    order_no TEXT PRIMARY KEY,
    decision TEXT NOT NULL CHECK (decision IN ('shipped', 'canceled')),
    waybill_no TEXT UNIQUE,
    ship_calls INTEGER NOT NULL DEFAULT 0,
    cancel_calls INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def connect() -> sqlite3.Connection:
    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(db_path),
        timeout=10,
        isolation_level=None,  # explicit BEGIN IMMEDIATE / COMMIT
        # FastAPI may enter a sync generator dependency, run the endpoint and
        # run teardown on different anyio worker threads under concurrency.
        # Each request owns one connection and uses it serially, so dropping
        # the same-thread check is safe; BEGIN IMMEDIATE serializes writers.
        check_same_thread=False,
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
