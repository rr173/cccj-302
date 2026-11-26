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
    -- Total units ever recorded via stock-in. 可订 = total - reserved - shipped
    -- - quarantined (never negative for new orders; a positive shortfall means
    -- existing reservations can no longer all be covered by healthy stock).
    total_units INTEGER NOT NULL DEFAULT 0 CHECK (total_units >= 0),
    reserved_units INTEGER NOT NULL DEFAULT 0 CHECK (reserved_units >= 0),
    shipped_units INTEGER NOT NULL DEFAULT 0 CHECK (shipped_units >= 0),
    -- Copies of a recalled print batch physically isolated in the warehouse.
    quarantined_units INTEGER NOT NULL DEFAULT 0 CHECK (quarantined_units >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Print batches.  An issue may be stocked in several batches; stock-ins
-- without a batch number are "unbatched" stock and are never guessed into a
-- batch.  A batch is identified by (issue_id, batch_no).
CREATE TABLE IF NOT EXISTS issue_batches (
    issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE RESTRICT,
    batch_no TEXT NOT NULL,
    total_units INTEGER NOT NULL DEFAULT 0 CHECK (total_units >= 0),
    quarantined_units INTEGER NOT NULL DEFAULT 0 CHECK (quarantined_units >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (issue_id, batch_no)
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

-- Recall (召回) of one print batch of one issue.  A recall is identified by
-- (issue_id, batch_no); repeating the same request returns the same recall.
CREATE TABLE IF NOT EXISTS recalls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE RESTRICT,
    batch_no TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    -- quarantine: units held back in the warehouse and removed from healthy
    -- available stock at recall time.
    quarantined_units INTEGER NOT NULL DEFAULT 0 CHECK (quarantined_units >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(issue_id, batch_no)
);

CREATE TABLE IF NOT EXISTS order_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no TEXT NOT NULL
        REFERENCES replenishment_orders(order_no) ON DELETE CASCADE,
    issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE RESTRICT,
    publication_id TEXT NOT NULL REFERENCES publications(id) ON DELETE RESTRICT,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    UNIQUE(order_no, issue_id)
);

-- Packing decided when the shipment was first accepted (受理发货).  Rows are
-- immutable once written: retries/restarts replay the same packing.  A line
-- may draw on several batches (one row per batch).  batch_no NULL on get_order
-- and shipment is the stock-in without a batch number.
CREATE TABLE IF NOT EXISTS shipment_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no TEXT NOT NULL
        REFERENCES replenishment_orders(order_no) ON DELETE CASCADE,
    issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE RESTRICT,
    batch_no TEXT,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    recall_id INTEGER REFERENCES recalls(id) ON DELETE RESTRICT,
    shipped_units INTEGER NOT NULL DEFAULT 0 CHECK (shipped_units >= 0),
    returned_units INTEGER NOT NULL DEFAULT 0 CHECK (returned_units >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(order_no, issue_id, batch_no)
);

-- Durable record of the shipment (waybill + actual batch allocation).  One
-- row per shipped order; allocation rows are cross-checked against it.
CREATE TABLE IF NOT EXISTS shipments (
    order_no TEXT PRIMARY KEY
        REFERENCES replenishment_orders(order_no) ON DELETE CASCADE,
    waybill_no TEXT NOT NULL UNIQUE,
    region_code TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Append-only inventory ledger. idem_key makes every stock movement
-- exactly-once even if finalization/recovery runs more than once.
CREATE TABLE IF NOT EXISTS stock_movements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    idem_key TEXT NOT NULL UNIQUE,
    issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE RESTRICT,
    batch_no TEXT,
    delta_total INTEGER NOT NULL DEFAULT 0,
    delta_reserved INTEGER NOT NULL DEFAULT 0,
    delta_shipped INTEGER NOT NULL DEFAULT 0,
    delta_quarantined INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL,
    ref_order_no TEXT,
    created_at TEXT NOT NULL
);

-- Warehouse returns (退回单): recalled copies physically returned for a
-- waybill.  Supports partial returns; identical retry is a no-op, different
-- content for the same return number is a conflict.
CREATE TABLE IF NOT EXISTS returns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    return_no TEXT NOT NULL UNIQUE,
    recall_id INTEGER NOT NULL REFERENCES recalls(id) ON DELETE RESTRICT,
    order_no TEXT NOT NULL
        REFERENCES replenishment_orders(order_no) ON DELETE RESTRICT,
    waybill_no TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    content_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS return_lines (
    return_id INTEGER NOT NULL REFERENCES returns(id) ON DELETE CASCADE,
    issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE RESTRICT,
    batch_no TEXT,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    UNIQUE(return_id, issue_id, batch_no)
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

-- ---------- Consignment (寄售) -------------------------------------------
-- A consignment order is a normal replenishment order (same stock/shipment
-- state machine) plus a fixed store and a fixed per-issue consignment unit
-- price.  Ordinary orders have no row here and never become consignment.
CREATE TABLE IF NOT EXISTS consignment_orders (
    order_no TEXT PRIMARY KEY
        REFERENCES replenishment_orders(order_no) ON DELETE RESTRICT,
    store_code TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_consignment_orders_store
    ON consignment_orders(store_code);

-- Per-issue consignment price fixed at order time, in integer cents (分).
CREATE TABLE IF NOT EXISTS consignment_prices (
    order_no TEXT NOT NULL
        REFERENCES replenishment_orders(order_no) ON DELETE CASCADE,
    issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE RESTRICT,
    unit_price_cents INTEGER NOT NULL CHECK (unit_price_cents > 0),
    PRIMARY KEY (order_no, issue_id)
);

-- Store sales reports (实销单): only confirmed-shipped consignment goods can
-- be reported.  Each document has its own business number; identical retries
-- replay, different content for the same number conflicts.
CREATE TABLE IF NOT EXISTS consignment_sales (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_no TEXT NOT NULL UNIQUE,
    order_no TEXT NOT NULL
        REFERENCES replenishment_orders(order_no) ON DELETE RESTRICT,
    waybill_no TEXT NOT NULL,
    store_code TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    content_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_consignment_sales_order
    ON consignment_sales(order_no);
CREATE INDEX IF NOT EXISTS idx_consignment_sales_store
    ON consignment_sales(store_code);

CREATE TABLE IF NOT EXISTS consignment_sale_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_id INTEGER NOT NULL
        REFERENCES consignment_sales(id) ON DELETE CASCADE,
    issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE RESTRICT,
    -- NULL batch_no means unbatched copies, counted separately.
    batch_no TEXT,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    -- Price copied from the order at posting time; immutable afterwards.
    unit_price_cents INTEGER NOT NULL CHECK (unit_price_cents > 0),
    -- Set once when a settlement bill includes this line.
    settlement_id INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE(sale_id, issue_id, batch_no)
);

CREATE INDEX IF NOT EXISTS idx_sale_lines_sale ON consignment_sale_lines(sale_id);
CREATE INDEX IF NOT EXISTS idx_sale_lines_settlement
    ON consignment_sale_lines(settlement_id);

-- Partial corrections (实销更正): reduce an original sale without overwriting
-- it and without any physical goods movement.
CREATE TABLE IF NOT EXISTS consignment_corrections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    correction_no TEXT NOT NULL UNIQUE,
    sale_id INTEGER NOT NULL
        REFERENCES consignment_sales(id) ON DELETE RESTRICT,
    order_no TEXT NOT NULL
        REFERENCES replenishment_orders(order_no) ON DELETE RESTRICT,
    store_code TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    content_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_consignment_corrections_order
    ON consignment_corrections(order_no);

CREATE TABLE IF NOT EXISTS consignment_correction_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    correction_id INTEGER NOT NULL
        REFERENCES consignment_corrections(id) ON DELETE CASCADE,
    sale_line_id INTEGER NOT NULL
        REFERENCES consignment_sale_lines(id) ON DELETE RESTRICT,
    issue_id TEXT NOT NULL,
    batch_no TEXT,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    settlement_id INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE(correction_id, sale_line_id)
);

CREATE INDEX IF NOT EXISTS idx_correction_lines_sale_line
    ON consignment_correction_lines(sale_line_id);
CREATE INDEX IF NOT EXISTS idx_correction_lines_settlement
    ON consignment_correction_lines(settlement_id);

-- Consignment waybill returns (寄售退回): one document may mix unsold copies
-- (only consume reportable slack, never touch money) and sold copies
-- (reference the original sale line and reverse its charge).
CREATE TABLE IF NOT EXISTS consignment_returns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    return_no TEXT NOT NULL UNIQUE,
    order_no TEXT NOT NULL
        REFERENCES replenishment_orders(order_no) ON DELETE RESTRICT,
    waybill_no TEXT NOT NULL,
    store_code TEXT NOT NULL,
    total_units INTEGER NOT NULL CHECK (total_units > 0),
    content_hash TEXT NOT NULL,
    content_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_consignment_returns_order
    ON consignment_returns(order_no);
CREATE INDEX IF NOT EXISTS idx_consignment_returns_store
    ON consignment_returns(store_code);

CREATE TABLE IF NOT EXISTS consignment_return_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    return_id INTEGER NOT NULL
        REFERENCES consignment_returns(id) ON DELETE CASCADE,
    -- unsold: never settled, only reduces reportable quantity.
    -- sold:   reverses money against the referenced original sale line.
    kind TEXT NOT NULL CHECK (kind IN ('unsold', 'sold')),
    issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE RESTRICT,
    batch_no TEXT,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    -- Required for kind='sold'; the original sale line being reversed.
    sale_line_id INTEGER
        REFERENCES consignment_sale_lines(id) ON DELETE RESTRICT,
    settlement_id INTEGER,
    created_at TEXT NOT NULL,
    UNIQUE(return_id, kind, issue_id, batch_no, sale_line_id)
);

CREATE INDEX IF NOT EXISTS idx_return_lines_return ON consignment_return_lines(return_id);
CREATE INDEX IF NOT EXISTS idx_return_lines_sale_line
    ON consignment_return_lines(sale_line_id);
CREATE INDEX IF NOT EXISTS idx_return_lines_settlement
    ON consignment_return_lines(settlement_id);

-- Settlement bills (结算单): all currently-unsettled sale / correction /
-- sold-return lines of one store are frozen into one immutable bill.
CREATE TABLE IF NOT EXISTS consignment_settlements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    settlement_no TEXT NOT NULL UNIQUE,
    store_code TEXT NOT NULL,
    -- Signed total in cents; zero and negative totals are allowed.
    total_amount_cents INTEGER NOT NULL,
    content_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_settlements_store
    ON consignment_settlements(store_code);

CREATE TABLE IF NOT EXISTS consignment_settlement_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    settlement_id INTEGER NOT NULL
        REFERENCES consignment_settlements(id) ON DELETE CASCADE,
    -- sale | correction | sold_return
    source_type TEXT NOT NULL
        CHECK (source_type IN ('sale', 'correction', 'sold_return')),
    source_doc_id INTEGER NOT NULL,
    source_doc_no TEXT NOT NULL,
    source_line_id INTEGER NOT NULL,
    order_no TEXT NOT NULL,
    waybill_no TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    batch_no TEXT,
    -- Copies are always a positive integer; the sign is carried by amount.
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    unit_price_cents INTEGER NOT NULL CHECK (unit_price_cents > 0),
    -- Signed amount in cents (sale positive, correction/return negative).
    amount_cents INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_settlement_entries_settlement
    ON consignment_settlement_entries(settlement_id);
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
        _migrate(conn)
        if seed_demo:
            _seed_demo(conn)
    finally:
        conn.close()


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {
        row["name"]
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring an older database up to the batch-recall schema (in place).

    Existing stock-ins simply count as unbatched stock: no batch is guessed
    for already-accepted or already-shipped orders from old databases.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        issue_cols = _table_columns(conn, "issues")
        if "quarantined_units" not in issue_cols:
            conn.execute(
                "ALTER TABLE issues ADD COLUMN quarantined_units "
                "INTEGER NOT NULL DEFAULT 0 CHECK (quarantined_units >= 0)"
            )
        movement_cols = _table_columns(conn, "stock_movements")
        if "batch_no" not in movement_cols:
            conn.execute("ALTER TABLE stock_movements ADD COLUMN batch_no TEXT")
        if "delta_quarantined" not in movement_cols:
            conn.execute(
                "ALTER TABLE stock_movements ADD COLUMN delta_quarantined "
                "INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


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
