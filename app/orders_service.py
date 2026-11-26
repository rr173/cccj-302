"""Replenishment orders, issue inventory, shipment and cancellation.

Concurrency conventions
------------------------
Every mutation takes the SQLite write lock with ``BEGIN IMMEDIATE`` and does
all reads + conditional writes inside that transaction.  HTTP calls to the
carrier happen *between* short transactions, never while holding a database
transaction open.

Stock invariants
----------------
For every issue: ``available = total_units - reserved_units - shipped_units``.
Reservation happens once at order creation; a terminal carrier verdict moves
reserved -> shipped (shipped) or releases reserved (canceled).  Conditional
UPDATEs plus the unique ``stock_movements.idem_key`` guarantee the books are
posted at most once per order line even under concurrent/repeated recovery.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from typing import Any

from . import service as rules_service
from .carrier_client import (
    CarrierOutcome,
    generate_waybill_no,
    get_gateway,
)
from .database import now_iso

ORDER_NO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
ISSUE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
BATCH_NO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/+\-]{0,127}$")
RETURN_NO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

STATUS_RESERVED = "reserved"
STATUS_ACCEPTED = "accepted"
STATUS_SHIPPED = "shipped"
STATUS_CANCELED = "canceled"
TERMINAL_STATUSES = {STATUS_SHIPPED, STATUS_CANCELED}


class OrderError(rules_service.ApiError):
    """Re-use the central ApiError type so main's handler renders it."""


# ---------------------------------------------------------------------------
# Input normalization (tolerant of a few common field-name spellings)
# ---------------------------------------------------------------------------


def first_key(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return None


def clean_order_no(order_no: str | None) -> str:
    if order_no is None or not str(order_no).strip():
        raise OrderError(422, "invalid_order_no", "order_no is required")
    value = str(order_no).strip()
    if not ORDER_NO_RE.fullmatch(value):
        raise OrderError(
            422,
            "invalid_order_no",
            "order_no must be 1-128 chars: letters, digits, '_', '.', ':' or '-' "
            "starting with a letter or digit",
        )
    return value


def clean_issue_id(issue_id: str | None) -> str:
    if issue_id is None or not str(issue_id).strip():
        raise OrderError(422, "invalid_issue_id", "issue_id is required")
    value = str(issue_id).strip()
    if not ISSUE_ID_RE.fullmatch(value):
        raise OrderError(
            422,
            "invalid_issue_id",
            "issue_id must be 1-128 chars: letters, digits, '_', '.', ':' or '-'",
        )
    return value


def clean_batch_no(batch_no: str | None) -> str | None:
    """Normalize an optional print-batch number (None/blank == unbatched)."""
    if batch_no is None:
        return None
    value = str(batch_no).strip()
    if not value:
        return None
    if not BATCH_NO_RE.fullmatch(value):
        raise OrderError(
            422,
            "invalid_batch_no",
            "batch_no must be 1-128 chars: letters, digits, '_', '.', ':', "
            "'/', '+' or '-' starting with a letter or digit",
        )
    return value


def clean_return_no(return_no: str | None) -> str:
    if return_no is None or not str(return_no).strip():
        raise OrderError(422, "invalid_return_no", "return_no is required")
    value = str(return_no).strip()
    if not RETURN_NO_RE.fullmatch(value):
        raise OrderError(
            422,
            "invalid_return_no",
            "return_no must be 1-128 chars: letters, digits, '_', '.', ':' or '-'",
        )
    return value


def parse_positive_int(value: Any, field: str = "quantity") -> int:
    if isinstance(value, bool):
        raise OrderError(422, f"invalid_{field}", f"{field} must be a positive integer")
    if isinstance(value, int):
        amount = value
    elif isinstance(value, float) and value.is_integer():
        amount = int(value)
    elif isinstance(value, str):
        try:
            amount = int(value.strip())
        except (TypeError, ValueError):
            raise OrderError(
                422, f"invalid_{field}", f"{field} must be a positive integer"
            ) from None
    else:
        raise OrderError(422, f"invalid_{field}", f"{field} must be a positive integer")
    if amount <= 0:
        raise OrderError(
            422, f"invalid_{field}", f"{field} must be a positive integer"
        )
    return amount


def normalize_lines(raw_lines: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_lines, list) or not raw_lines:
        raise OrderError(
            422, "invalid_lines", "lines must be a non-empty list of issue quantities"
        )

    lines: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_lines):
        if not isinstance(raw, dict):
            raise OrderError(
                422, "invalid_lines", f"line {index} must be an object"
            )
        issue_id = first_key(
            raw, "issue_id", "issueId", "issue", "issue_code", "issueCode",
            "period_id", "periodId", "period", "sku",
        )
        publication_id = first_key(raw, "publication_id", "publicationId", "publication")
        issue_label = first_key(
            raw,
            "issue_label", "issueLabel", "period_label", "label", "name",
            "issue_number", "issueNumber", "issue_no", "number", "period_code",
        )
        quantity = first_key(
            raw, "quantity", "qty", "copies", "count", "amount", "units"
        )
        qty = parse_positive_int(quantity, "quantity")

        if issue_id is None and publication_id is not None and issue_label is not None:
            # Resolved later against the database via (publication_id, label).
            lines.append(
                {
                    "issue_id": None,
                    "publication_id": str(publication_id),
                    "issue_label": str(issue_label),
                    "quantity": qty,
                }
            )
            continue

        issue_id = clean_issue_id(issue_id)
        if issue_id in seen:
            raise OrderError(
                422,
                "duplicate_issue_line",
                f"issue {issue_id} appears in more than one line; "
                "merge it into one quantity",
            )
        seen.add(issue_id)
        lines.append({"issue_id": issue_id, "quantity": qty})

    return lines


def canonical_content(region_code: str, lines: list[dict[str, Any]]) -> tuple[str, str]:
    compact_lines = sorted(
        ((line["issue_id"], int(line["quantity"])) for line in lines),
        key=lambda item: item[0],
    )
    canonical = json.dumps(
        {"region_code": region_code, "lines": compact_lines},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return canonical, hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Issue catalog & warehouse stock-in
# ---------------------------------------------------------------------------


def issue_representation(conn: sqlite3.Connection, issue_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
    if row is None:
        raise rules_service.NotFoundError("issue")
    return _issue_dict(row)


def _issue_dict(row: sqlite3.Row) -> dict[str, Any]:
    total = int(row["total_units"])
    reserved = int(row["reserved_units"])
    shipped = int(row["shipped_units"])
    quarantined = int(row["quarantined_units"])
    # Healthy orderable stock.  Existing reservations are deducted first and
    # can never be taken by new orders.  A recall can leave reservations
    # uncovered; the orderable count is then 0 (never negative) and the
    # uncovered demand is reported separately.
    raw_available = total - reserved - shipped - quarantined
    available = max(0, raw_available)
    uncovered = max(0, -raw_available)
    return {
        "issue_id": row["id"],
        "id": row["id"],
        "code": row["id"],
        "publication_id": row["publication_id"],
        "label": row["label"],
        "name": row["label"],
        "total": total,
        "total_units": total,
        "total_quantity": total,
        "stock_total": total,
        "stock": total,
        "reserved": reserved,
        "reserved_units": reserved,
        "reserved_quantity": reserved,
        "reserved_qty": reserved,
        "shipped": shipped,
        "shipped_units": shipped,
        "shipped_quantity": shipped,
        "shipped_qty": shipped,
        "quarantined": quarantined,
        "quarantined_units": quarantined,
        "recalled": quarantined,
        # available is the *healthy* orderable stock: recalled copies are
        # removed immediately and can never be used for new orders or later
        # shipments.
        "available": available,
        "available_units": available,
        "available_quantity": available,
        "available_qty": available,
        "orderable": available,
        "orderable_quantity": available,
        # Reservation demand that healthy stock can no longer cover (e.g. a
        # recall hit reserved orders).  It is kept reserved, not canceled.
        "uncovered_reserved_units": uncovered,
        "reservation_shortfall": uncovered,
        "inventory": {
            "total": total,
            "available": available,
            "reserved": reserved,
            "shipped": shipped,
            "quarantined": quarantined,
        },
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def batch_representation(conn: sqlite3.Connection, issue_id: str) -> dict[str, Any]:
    """Physical batch breakdown of one issue (unbatched stock uses key None)."""
    rows = conn.execute(
        """
        SELECT batch_no, total_units, quarantined_units
        FROM issue_batches
        WHERE issue_id = ?
        ORDER BY batch_no
        """,
        (issue_id,),
    ).fetchall()
    batches: list[dict[str, Any]] = []
    batched_total = 0
    for row in rows:
        batched_total += int(row["total_units"])
        batches.append(
            {
                "batch_no": row["batch_no"],
                "total": int(row["total_units"]),
                "quarantined": int(row["quarantined_units"]),
            }
        )
    issue = conn.execute(
        "SELECT total_units FROM issues WHERE id = ?", (issue_id,)
    ).fetchone()
    if issue is None:
        raise rules_service.NotFoundError("issue")
    unbatched_total = int(issue["total_units"]) - batched_total
    batches.insert(
        0,
        {"batch_no": None, "total": unbatched_total, "quarantined": 0},
    )
    return {
        "issue_id": issue_id,
        "batches": batches,
        "items": batches,
    }


def list_batches(conn: sqlite3.Connection, issue_id: str) -> dict[str, Any]:
    return batch_representation(conn, issue_id)


def _committed_by_batch(
    conn: sqlite3.Connection, issue_id: str
) -> dict[Any, int]:
    """Copies already physically committed to accepted/shipped orders, by batch.

    Shipped allocations are counted by ``shipped_units``; an accepted order's
    allocation rows are fully committed (its shipment is in flight).  Canceled
    orders' rows are deleted at settlement.
    """
    rows = conn.execute(
        """
        SELECT sa.batch_no,
               SUM(sa.shipped_units
                   + CASE WHEN o.status = 'accepted' THEN sa.quantity ELSE 0 END)
                   AS qty
        FROM shipment_allocations sa
        JOIN replenishment_orders o ON o.order_no = sa.order_no
        WHERE sa.issue_id = ? AND o.status IN ('accepted', 'shipped')
        GROUP BY sa.batch_no
        """,
        (issue_id,),
    ).fetchall()
    by_batch: dict[Any, int] = {}
    for row in rows:
        by_batch[row["batch_no"]] = int(row["qty"])
    return by_batch


def _unattributed_committed(
    conn: sqlite3.Connection, issue_id: str
) -> tuple[int, int]:
    """(all, shipped) copies of accepted/shipped orders with no allocations.

    Old databases have orders that were accepted or shipped before batch
    tracking existed.  Their batch is unknown and never guessed, so their
    copies are charged to unbatched stock.
    """
    rows = conn.execute(
        """
        SELECT o.status, ol.quantity
        FROM order_lines ol
        JOIN replenishment_orders o ON o.order_no = ol.order_no
        WHERE ol.issue_id = ? AND o.status IN ('accepted', 'shipped')
          AND NOT EXISTS (
              SELECT 1 FROM shipment_allocations sa
              WHERE sa.order_no = ol.order_no AND sa.issue_id = ol.issue_id
          )
        """,
        (issue_id,),
    ).fetchall()
    total = sum(int(row["quantity"]) for row in rows)
    shipped = sum(
        int(row["quantity"]) for row in rows if row["status"] == "shipped"
    )
    return total, shipped


def _batch_free_stock(
    conn: sqlite3.Connection,
    issue_row: sqlite3.Row,
    batch_no: str | None,
    committed_by_batch: dict[Any, int],
) -> int:
    if batch_no is None:
        batched_total = conn.execute(
            "SELECT COALESCE(SUM(total_units), 0) AS total FROM issue_batches "
            "WHERE issue_id = ?",
            (issue_row["id"],),
        ).fetchone()["total"]
        total = int(issue_row["total_units"]) - int(batched_total)
        quarantined = 0
        # Copies of legacy accepted/shipped orders have no batch and are never
        # guessed into one; they consume unbatched physical stock.
        extra_committed = _unattributed_committed(conn, issue_row["id"])[0]
    else:
        row = conn.execute(
            "SELECT total_units, quarantined_units FROM issue_batches "
            "WHERE issue_id = ? AND batch_no = ?",
            (issue_row["id"], batch_no),
        ).fetchone()
        if row is None:
            return 0
        total = int(row["total_units"])
        quarantined = int(row["quarantined_units"])
        extra_committed = 0
    return (
        total
        - quarantined
        - int(committed_by_batch.get(batch_no, 0))
        - extra_committed
    )


def _recall_for_batch(
    conn: sqlite3.Connection, issue_id: str, batch_no: str | None
) -> sqlite3.Row | None:
    if batch_no is None:
        return None
    return conn.execute(
        "SELECT * FROM recalls WHERE issue_id = ? AND batch_no = ?",
        (issue_id, batch_no),
    ).fetchone()


def _accepted_commit_units(conn: sqlite3.Connection, issue_id: str) -> int:
    """Healthy copies locked by accepted (not yet settled) shipments.

    Includes allocations frozen at acceptance plus legacy accepted orders
    that predate batch tracking.  Shipped copies are tracked separately in
    ``issues.shipped_units``.
    """
    accepted_alloc = conn.execute(
        """
        SELECT COALESCE(SUM(sa.quantity), 0) q
        FROM shipment_allocations sa
        JOIN replenishment_orders o ON o.order_no = sa.order_no
        WHERE sa.issue_id = ? AND o.status = 'accepted'
        """,
        (issue_id,),
    ).fetchone()["q"]
    legacy_total, legacy_shipped = _unattributed_committed(conn, issue_id)
    legacy_accepted = legacy_total - legacy_shipped
    return int(accepted_alloc) + legacy_accepted


def _healthy_free_stock(conn: sqlite3.Connection, issue_row: sqlite3.Row) -> int:
    """Healthy physical stock not yet committed to accepted/shipped shipments.

    Reservations are not batch-specific and are honored in request order:
    each first-acceptance claims the healthy stock it needs, and any order
    that cannot be covered by what remains is blocked (reservation kept).
    New *orders* are separately gated by ``available`` which subtracts all
    reservations, so they can never take reserved demand.
    """
    return (
        int(issue_row["total_units"])
        - int(issue_row["quarantined_units"])
        - int(issue_row["shipped_units"])
        - _accepted_commit_units(conn, issue_row["id"])
    )


def _allocate_healthy_batches(
    conn: sqlite3.Connection,
    order_no: str,
    issue_row: sqlite3.Row,
    quantity: int,
    ts: str,
) -> list[tuple[str | None, int, int | None]]:
    """Freeze the packing for one accepted order line.

    Returns ``(batch_no, quantity, recall_id)`` rows.  Recalled batches are
    never allocated; unbatched (legacy) stock is used only after all batched
    healthy stock has been consumed.  Raises ``ship_blocked_by_recall`` when
    healthy, non-recalled stock cannot cover the whole line.
    """
    free_total = _healthy_free_stock(conn, issue_row)
    if free_total < quantity:
        raise OrderError(
            409,
            "ship_blocked_by_recall",
            "the recalled batches left too little healthy stock to complete "
            "this order; the reservation is retained for restock or cancel",
            {
                "issue_id": issue_row["id"],
                "required": quantity,
                "healthy_available": max(0, free_total),
                "quarantined": int(issue_row["quarantined_units"]),
                "retry": "stock-in healthy copies and ship again, or cancel",
            },
        )

    batch_rows = conn.execute(
        "SELECT batch_no, created_at FROM issue_batches WHERE issue_id = ? "
        "ORDER BY created_at, batch_no",
        (issue_row["id"],),
    ).fetchall()
    candidates: list[str | None] = [row["batch_no"] for row in batch_rows]
    candidates.append(None)  # unbatched legacy stock comes last

    committed_by_batch = _committed_by_batch(conn, issue_row["id"])
    chosen: list[tuple[str | None, int, int | None]] = []
    remaining = quantity
    for batch_no in candidates:
        if remaining <= 0:
            break
        free = _batch_free_stock(conn, issue_row, batch_no, committed_by_batch)
        if free <= 0:
            continue
        take = min(free, remaining)
        recall = _recall_for_batch(conn, issue_row["id"], batch_no)
        chosen.append(
            (batch_no, take, int(recall["id"]) if recall is not None else None)
        )
        remaining -= take
    if remaining > 0:  # pragma: no cover - free_total check above covers this
        raise OrderError(
            409,
            "ship_blocked_by_recall",
            "could not assemble healthy stock for this line",
            {"issue_id": issue_row["id"], "missing": remaining},
        )

    for batch_no, qty, recall_id in chosen:
        conn.execute(
            """
            INSERT INTO shipment_allocations (
                order_no, issue_id, batch_no, quantity, recall_id,
                shipped_units, returned_units, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)
            """,
            (order_no, issue_row["id"], batch_no, qty, recall_id, ts, ts),
        )
    return chosen


def _allocation_rows(conn: sqlite3.Connection, order_no: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM shipment_allocations WHERE order_no = ?",
        (order_no,),
    ).fetchall()


def _allocation_is_recalled(conn: sqlite3.Connection, alloc: sqlite3.Row) -> bool:
    if alloc["recall_id"] is not None:
        return True
    return _recall_for_batch(conn, alloc["issue_id"], alloc["batch_no"]) is not None


def _quarantine_released_allocations(
    conn: sqlite3.Connection, order_no: str, issue_id: str, ts: str
) -> int:
    """Accepted shipment canceled: recalled copies come back to quarantine."""
    total = 0
    for alloc in _allocation_rows(conn, order_no):
        if alloc["issue_id"] != issue_id:
            continue
        if not _allocation_is_recalled(conn, alloc):
            continue
        qty = int(alloc["quantity"])
        recall = _recall_for_batch(conn, alloc["issue_id"], alloc["batch_no"])
        if recall is None:  # pragma: no cover - recall_id implies a row
            continue
        conn.execute(
            "UPDATE issues SET quarantined_units = quarantined_units + ?, "
            "updated_at = ? WHERE id = ?",
            (qty, ts, issue_id),
        )
        conn.execute(
            "UPDATE issue_batches SET quarantined_units = quarantined_units + ?, "
            "updated_at = ? WHERE issue_id = ? AND batch_no = ?",
            (qty, ts, issue_id, alloc["batch_no"]),
        )
        conn.execute(
            "UPDATE recalls SET quarantined_units = quarantined_units + ?, "
            "updated_at = ? WHERE id = ?",
            (qty, ts, recall["id"]),
        )
        conn.execute(
            """
            INSERT INTO stock_movements (
                idem_key, issue_id, batch_no, delta_total, delta_reserved,
                delta_shipped, delta_quarantined, reason, ref_order_no,
                created_at
            ) VALUES (?, ?, ?, 0, 0, 0, ?, 'recall_cancel_quarantine', ?, ?)
            """,
            (
                f"{order_no}:recall_quarantine:{issue_id}:"
                f"{alloc['batch_no'] if alloc['batch_no'] is not None else 'unbatched'}",
                issue_id,
                alloc["batch_no"],
                qty,
                order_no,
                ts,
            ),
        )
        total += qty
    return total


# ---------------------------------------------------------------------------
# Print-batch recalls
# ---------------------------------------------------------------------------


def _recall_dict(
    conn: sqlite3.Connection, recall: sqlite3.Row
) -> dict[str, Any]:
    issue_id = recall["issue_id"]
    batch_no = recall["batch_no"]

    batch = conn.execute(
        "SELECT * FROM issue_batches WHERE issue_id = ? AND batch_no = ?",
        (issue_id, batch_no),
    ).fetchone()

    pending_alloc_rows = conn.execute(
        """
        SELECT sa.order_no, sa.issue_id, sa.batch_no, sa.quantity,
               o.status, o.region_code
        FROM shipment_allocations sa
        JOIN replenishment_orders o ON o.order_no = sa.order_no
        WHERE sa.issue_id = ? AND sa.batch_no = ? AND o.status = 'accepted'
        ORDER BY sa.order_no
        """,
        (issue_id, batch_no),
    ).fetchall()
    pending_orders: list[dict[str, Any]] = []
    for row in pending_alloc_rows:
        pending_orders.append(
            {
                "order_no": row["order_no"],
                "region_code": row["region_code"],
                "status": "accepted",
                "quantity": int(row["quantity"]),
                "carrier_result": "undetermined",
                "recalled_units": int(row["quantity"]),
            }
        )

    shipped_alloc_rows = conn.execute(
        """
        SELECT sa.order_no, sa.issue_id, sa.batch_no, sa.quantity,
               sa.returned_units, o.waybill_no, o.finalized_at, o.region_code
        FROM shipment_allocations sa
        JOIN replenishment_orders o ON o.order_no = sa.order_no
        JOIN shipments s ON s.order_no = o.order_no
        WHERE sa.issue_id = ? AND sa.batch_no = ? AND o.status = 'shipped'
        ORDER BY sa.order_no
        """,
        (issue_id, batch_no),
    ).fetchall()
    waybills: list[dict[str, Any]] = []
    shipped_recalled = 0
    returned_total = 0
    for row in shipped_alloc_rows:
        shipped = int(row["quantity"])
        returned = int(row["returned_units"])
        shipped_recalled += shipped
        returned_total += returned
        waybills.append(
            {
                "order_no": row["order_no"],
                "waybill_no": row["waybill_no"],
                "region_code": row["region_code"],
                "status": "shipped",
                "shipped_at": row["finalized_at"],
                "recalled_units": shipped,
                "units_to_recover": shipped,
                "returned_units": returned,
                "outstanding_units": max(0, shipped - returned),
            }
        )

    return {
        "recall_id": int(recall["id"]),
        "id": int(recall["id"]),
        "issue_id": issue_id,
        "publication_id": conn.execute(
            "SELECT publication_id FROM issues WHERE id = ?", (issue_id,)
        ).fetchone()["publication_id"],
        "batch_no": batch_no,
        "reason": recall["reason"],
        "status": "active",
        "batch_total_units": int(batch["total_units"]) if batch else 0,
        "quarantined_units": int(recall["quarantined_units"]),
        "affected_pending_orders": pending_orders,
        "affected_pending_units": sum(p["quantity"] for p in pending_orders),
        "shipped_waybills": waybills,
        "shipped_recalled_units": shipped_recalled,
        "returned_units": returned_total,
        "outstanding_units": sum(w["outstanding_units"] for w in waybills),
        "created_at": recall["created_at"],
        "updated_at": recall["updated_at"],
    }


def create_recall(
    conn: sqlite3.Connection,
    issue_id: str,
    batch_no: str | None,
    reason: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Recall one print batch.  Idempotent per (issue_id, batch_no)."""
    issue_id = clean_issue_id(issue_id)
    batch = clean_batch_no(batch_no)
    if batch is None:
        raise OrderError(
            422, "invalid_batch_no", "batch_no is required to recall print stock"
        )
    reason_text = (reason or "").strip()[:500]

    conn.execute("BEGIN IMMEDIATE")
    try:
        issue_row = conn.execute(
            "SELECT * FROM issues WHERE id = ?", (issue_id,)
        ).fetchone()
        if issue_row is None:
            conn.execute("ROLLBACK")
            raise rules_service.NotFoundError("issue")
        batch_row = conn.execute(
            "SELECT * FROM issue_batches WHERE issue_id = ? AND batch_no = ?",
            (issue_id, batch),
        ).fetchone()
        if batch_row is None:
            conn.execute("ROLLBACK")
            raise OrderError(
                422,
                "unknown_batch",
                f"issue {issue_id} has no print batch {batch}",
                {"issue_id": issue_id, "batch_no": batch},
            )

        existing = conn.execute(
            "SELECT * FROM recalls WHERE issue_id = ? AND batch_no = ?",
            (issue_id, batch),
        ).fetchone()
        if existing is not None:
            conn.execute("COMMIT")
            return _recall_dict(conn, existing), False

        ts = now_iso()
        locked = conn.execute(
            """
            SELECT COALESCE(SUM(sa.quantity), 0) AS qty
            FROM shipment_allocations sa
            JOIN replenishment_orders o ON o.order_no = sa.order_no
            WHERE sa.issue_id = ? AND sa.batch_no = ?
              AND o.status IN ('accepted', 'shipped')
            """,
            (issue_id, batch),
        ).fetchone()["qty"]
        quarantine = max(
            0,
            int(batch_row["total_units"])
            - int(batch_row["quarantined_units"])
            - int(locked),
        )

        cur = conn.execute(
            """
            INSERT INTO recalls (
                issue_id, batch_no, reason, quarantined_units,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (issue_id, batch, reason_text, quarantine, ts, ts),
        )
        recall_id = int(cur.lastrowid)

        if quarantine > 0:
            conn.execute(
                "UPDATE issues SET quarantined_units = quarantined_units + ?, "
                "updated_at = ? WHERE id = ?",
                (quarantine, ts, issue_id),
            )
            conn.execute(
                "UPDATE issue_batches SET quarantined_units = quarantined_units + ?, "
                "updated_at = ? WHERE issue_id = ? AND batch_no = ?",
                (quarantine, ts, issue_id, batch),
            )
            conn.execute(
                """
                INSERT INTO stock_movements (
                    idem_key, issue_id, batch_no, delta_total, delta_reserved,
                    delta_shipped, delta_quarantined, reason, created_at
                ) VALUES (?, ?, ?, 0, 0, 0, ?, 'recall_quarantine', ?)
                """,
                (
                    f"recall:{issue_id}:{batch}:quarantine",
                    issue_id,
                    batch,
                    quarantine,
                    ts,
                ),
            )
        conn.execute("COMMIT")
    except rules_service.ApiError:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return _recall_dict(conn, _fetch_recall_row(conn, recall_id)), True


def _fetch_recall_row(conn: sqlite3.Connection, recall_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM recalls WHERE id = ?", (recall_id,)).fetchone()
    if row is None:
        raise rules_service.NotFoundError("recall")
    return row


def get_recall(conn: sqlite3.Connection, recall_id: int) -> dict[str, Any]:
    return _recall_dict(conn, _fetch_recall_row(conn, recall_id))


def list_recalls(
    conn: sqlite3.Connection,
    issue_id: str | None = None,
    batch_no: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if issue_id:
        clauses.append("issue_id = ?")
        params.append(issue_id)
    if batch_no:
        clauses.append("batch_no = ?")
        params.append(batch_no)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM recalls{where} ORDER BY id", params
    ).fetchall()
    return [_recall_dict(conn, row) for row in rows]


# ---------------------------------------------------------------------------
# Warehouse returns against a recall + waybill
# ---------------------------------------------------------------------------


def _canonical_return(
    recall_id: int, order_no: str, lines: list[dict[str, Any]]
) -> tuple[str, str]:
    compact = sorted(
        [
            (line["issue_id"], line["batch_no"], int(line["quantity"]))
            for line in lines
        ],
        key=lambda item: (item[0], item[1] or "", item[2]),
    )
    canonical = json.dumps(
        {
            "recall_id": recall_id,
            "order_no": order_no,
            "lines": compact,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return canonical, hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def record_return(
    conn: sqlite3.Connection,
    return_no: str,
    recall_id: int,
    waybill_no: str | None = None,
    order_no: str | None = None,
    raw_lines: list[dict[str, Any]] | None = None,
    quantity: Any = None,
) -> tuple[dict[str, Any], bool]:
    """Record physical returned copies for a recall + shipped waybill.

    Partial returns are allowed.  The same return_no with identical content
    is a replay; different content is a conflict.  Cumulative returned units
    can never exceed the recalled batch units on that waybill.
    """
    return_no = clean_return_no(return_no)
    conn.execute("BEGIN IMMEDIATE")
    try:
        recall = _fetch_recall_row(conn, int(recall_id))

        # Resolve the waybill / order inside the transaction.
        if order_no:
            order_no = clean_order_no(order_no)
        if waybill_no:
            waybill_no = str(waybill_no).strip()
            shipment = conn.execute(
                "SELECT * FROM shipments WHERE waybill_no = ?", (waybill_no,)
            ).fetchone()
            if shipment is None:
                conn.execute("ROLLBACK")
                raise OrderError(
                    404,
                    "unknown_waybill",
                    f"no shipped waybill {waybill_no}",
                )
            if order_no and shipment["order_no"] != order_no:
                conn.execute("ROLLBACK")
                raise OrderError(
                    409,
                    "waybill_order_mismatch",
                    "waybill_no and order_no refer to different shipments",
                )
            order_no = shipment["order_no"]
        elif order_no:
            shipment = conn.execute(
                "SELECT * FROM shipments WHERE order_no = ?", (order_no,)
            ).fetchone()
            if shipment is None:
                conn.execute("ROLLBACK")
                raise OrderError(
                    404, "unknown_waybill", f"order {order_no} was never shipped"
                )
            waybill_no = shipment["waybill_no"]
        else:
            conn.execute("ROLLBACK")
            raise OrderError(
                422,
                "waybill_required",
                "waybill_no or order_no is required for a return",
            )

        order = conn.execute(
            "SELECT * FROM replenishment_orders WHERE order_no = ?", (order_no,)
        ).fetchone()
        if order is None or order["status"] != STATUS_SHIPPED:
            conn.execute("ROLLBACK")
            raise OrderError(
                409,
                "return_not_shipped",
                "returns can only be recorded against a confirmed shipment",
                {"order_no": order_no, "status": order["status"] if order else None},
            )

        # The waybill must actually contain recalled units of this recall.
        shipped_recalled = conn.execute(
            """
            SELECT sa.quantity, sa.id, sa.issue_id, sa.batch_no
            FROM shipment_allocations sa
            JOIN recalls r ON r.issue_id = sa.issue_id AND r.batch_no = sa.batch_no
            WHERE sa.order_no = ? AND r.id = ?
            """,
            (order_no, recall["id"]),
        ).fetchall()
        if not shipped_recalled:
            conn.execute("ROLLBACK")
            raise OrderError(
                409,
                "waybill_not_affected",
                "this waybill contains no shipped copies of the recalled batch",
                {"order_no": order_no, "recall_id": int(recall["id"])},
            )

        if raw_lines is None or (isinstance(raw_lines, list) and not raw_lines):
            if quantity is None:
                conn.execute("ROLLBACK")
                raise OrderError(
                    422, "invalid_return_lines", "return lines or quantity is required"
                )
            raw_lines = [{"quantity": quantity}]

        if not isinstance(raw_lines, list):
            conn.execute("ROLLBACK")
            raise OrderError(422, "invalid_return_lines", "lines must be a list")

        lines: list[dict[str, Any]] = []
        seen: set[tuple[str, str | None]] = set()
        for index, raw in enumerate(raw_lines):
            if not isinstance(raw, dict):
                conn.execute("ROLLBACK")
                raise OrderError(
                    422, "invalid_return_lines", f"line {index} must be an object"
                )
            qty = parse_positive_int(
                first_key(raw, "quantity", "qty", "copies", "count", "amount", "units"),
                "quantity",
            )
            line_issue = first_key(raw, "issue_id", "issue", "issue_code") or recall["issue_id"]
            line_batch = first_key(raw, "batch_no", "batchNo", "batch", "print_batch")
            line_batch = line_batch or recall["batch_no"]
            if str(line_issue) != recall["issue_id"] or str(line_batch) != recall["batch_no"]:
                conn.execute("ROLLBACK")
                raise OrderError(
                    422,
                    "return_line_mismatch",
                    "return lines must refer to the recalled issue/batch",
                    {
                        "expected": {
                            "issue_id": recall["issue_id"],
                            "batch_no": recall["batch_no"],
                        },
                        "line": index,
                    },
                )
            key = (recall["issue_id"], recall["batch_no"])
            if key in seen:
                conn.execute("ROLLBACK")
                raise OrderError(
                    422,
                    "duplicate_return_line",
                    "duplicate issue/batch line; merge the quantities",
                )
            seen.add(key)
            lines.append(
                {
                    "issue_id": recall["issue_id"],
                    "batch_no": recall["batch_no"],
                    "quantity": qty,
                }
            )

        canonical, content_hash = _canonical_return(int(recall["id"]), order_no, lines)

        existing = conn.execute(
            "SELECT * FROM returns WHERE return_no = ?", (return_no,)
        ).fetchone()
        if existing is not None:
            if existing["content_hash"] != content_hash:
                conn.execute("ROLLBACK")
                raise OrderError(
                    409,
                    "return_content_conflict",
                    "return_no was already recorded with different content",
                    {
                        "return_no": return_no,
                        "original_content": json.loads(existing["content_json"]),
                    },
                )
            conn.execute("COMMIT")
            return _return_dict(conn, existing), True

        requested = sum(line["quantity"] for line in lines)
        prior_rows = conn.execute(
            """
            SELECT sa.id, sa.quantity, sa.returned_units, sa.issue_id, sa.batch_no
            FROM shipment_allocations sa
            JOIN recalls r ON r.issue_id = sa.issue_id AND r.batch_no = sa.batch_no
            WHERE sa.order_no = ? AND r.id = ?
            """,
            (order_no, recall["id"]),
        ).fetchall()
        prior_total = sum(int(row["returned_units"]) for row in prior_rows)
        capacity = sum(int(row["quantity"]) for row in prior_rows)
        if requested > capacity - prior_total:
            conn.execute("ROLLBACK")
            raise OrderError(
                409,
                "return_exceeds_shipped",
                "cumulative returned copies would exceed the recalled batch "
                "units shipped on this waybill",
                {
                    "recall_id": int(recall["id"]),
                    "order_no": order_no,
                    "waybill_no": waybill_no,
                    "shipped_recalled_units": capacity,
                    "already_returned": prior_total,
                    "requested": requested,
                    "remaining": max(0, capacity - prior_total),
                },
            )

        # On a consignment waybill the physical-only recall return is still
        # recovered stock, so it must respect the same waybill invariant as a
        # consignment unsold return: net_sold + recovered <= shipped.  This
        # entry never carries money or sales attribution; it simply cannot
        # take back more physical copies than remain reportable on each
        # (issue, batch), and it cannot bypass the consignment checks.
        consignment_row = conn.execute(
            "SELECT 1 FROM consignment_orders WHERE order_no = ?", (order_no,)
        ).fetchone()
        if consignment_row is not None:
            from . import consignment_service as consign

            requested_by_key: dict[tuple[str, str | None], int] = {}
            for line in lines:
                key = (line["issue_id"], line["batch_no"])
                requested_by_key[key] = requested_by_key.get(key, 0) + line["quantity"]
            for (issue_id, batch_no), qty in requested_by_key.items():
                counters = consign.waybill_counters(
                    conn, order_no, issue_id, batch_no
                )
                if qty > counters["reportable"]:
                    conn.execute("ROLLBACK")
                    raise OrderError(
                        409,
                        "return_exceeds_shipped",
                        "on a consignment waybill, physical recall returns plus "
                        "net sold copies cannot exceed the quantity shipped; "
                        "sold copies must come back as a sold consignment return",
                        {
                            "recall_id": int(recall["id"]),
                            "order_no": order_no,
                            "waybill_no": waybill_no,
                            "issue_id": issue_id,
                            "batch_no": batch_no,
                            "requested": qty,
                            **counters,
                        },
                    )

        ts = now_iso()
        cur = conn.execute(
            """
            INSERT INTO returns (
                return_no, recall_id, order_no, waybill_no,
                content_hash, content_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                return_no,
                int(recall["id"]),
                order_no,
                waybill_no,
                content_hash,
                canonical,
                ts,
            ),
        )
        return_id = int(cur.lastrowid)
        for line in lines:
            conn.execute(
                """
                INSERT INTO return_lines (
                    return_id, issue_id, batch_no, quantity
                ) VALUES (?, ?, ?, ?)
                """,
                (return_id, line["issue_id"], line["batch_no"], line["quantity"]),
            )

        # Attribute the returned quantity to the waybill's recalled
        # allocation(s).  Returned copies are counted separately: they never
        # become orderable again and the original shipment record is kept.
        remaining = requested
        for row in prior_rows:
            room = int(row["quantity"]) - int(row["returned_units"])
            if remaining <= 0:
                break
            take = min(room, remaining)
            if take <= 0:
                continue
            conn.execute(
                "UPDATE shipment_allocations SET returned_units = returned_units + ?, "
                "updated_at = ? WHERE id = ?",
                (take, ts, row["id"]),
            )
            remaining -= take
        if remaining > 0:  # pragma: no cover - capacity check above
            conn.execute("ROLLBACK")
            raise OrderError(
                409, "return_exceeds_shipped", "return attribution failed"
            )

        conn.execute("COMMIT")
    except rules_service.ApiError:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return _return_dict(conn, _fetch_return_row(conn, return_id)), False


def _fetch_return_row(conn: sqlite3.Connection, return_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM returns WHERE id = ?", (return_id,)).fetchone()
    if row is None:
        raise rules_service.NotFoundError("return")
    return row


def _return_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    line_rows = conn.execute(
        "SELECT issue_id, batch_no, quantity FROM return_lines WHERE return_id = ? "
        "ORDER BY issue_id, batch_no",
        (row["id"],),
    ).fetchall()
    lines = [
        {
            "issue_id": lr["issue_id"],
            "batch_no": lr["batch_no"],
            "quantity": int(lr["quantity"]),
        }
        for lr in line_rows
    ]
    return {
        "return_id": int(row["id"]),
        "id": int(row["id"]),
        "return_no": row["return_no"],
        "recall_id": int(row["recall_id"]),
        "order_no": row["order_no"],
        "waybill_no": row["waybill_no"],
        "lines": lines,
        "total_units": sum(line["quantity"] for line in lines),
        "created_at": row["created_at"],
    }


def list_returns(
    conn: sqlite3.Connection,
    recall_id: int | None = None,
    order_no: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if recall_id is not None:
        clauses.append("recall_id = ?")
        params.append(int(recall_id))
    if order_no:
        clauses.append("order_no = ?")
        params.append(order_no)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM returns{where} ORDER BY id", params
    ).fetchall()
    return [_return_dict(conn, row) for row in rows]



def list_issues(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM issues ORDER BY id").fetchall()
    return [_issue_dict(row) for row in rows]


def create_issue(
    conn: sqlite3.Connection,
    issue_id: str,
    publication_id: str,
    label: str | None = None,
) -> dict[str, Any]:
    issue_id = clean_issue_id(issue_id)
    if not publication_id or not str(publication_id).strip():
        raise OrderError(422, "invalid_publication_id", "publication_id is required")
    publication_id = str(publication_id).strip()
    label = (label or issue_id).strip()[:200]

    conn.execute("BEGIN IMMEDIATE")
    try:
        pub = conn.execute(
            "SELECT 1 FROM publications WHERE id = ?", (publication_id,)
        ).fetchone()
        if pub is None:
            conn.execute("ROLLBACK")
            raise rules_service.NotFoundError("publication")
        existing = conn.execute(
            "SELECT 1 FROM issues WHERE id = ?", (issue_id,)
        ).fetchone()
        if existing:
            conn.execute("ROLLBACK")
            raise OrderError(409, "issue_exists", "issue id already exists")
        ts = now_iso()
        conn.execute(
            """
            INSERT INTO issues (id, publication_id, label, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (issue_id, publication_id, label, ts, ts),
        )
        conn.execute("COMMIT")
    except rules_service.ApiError:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return issue_representation(conn, issue_id)


def stock_in(
    conn: sqlite3.Connection,
    issue_id: str,
    amount: Any,
    idempotency_key: str | None = None,
    note: str | None = None,
    publication_id: str | None = None,
    label: str | None = None,
    batch_no: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Record replenished copies. Returns (issue, replayed).

    If the issue does not exist but ``publication_id`` is supplied, create
    the issue on the fly (warehouse stock-in commonly names a new period).

    ``batch_no`` is optional: the same issue may be stocked in several print
    batches, and stock-in without a batch number is unbatched stock (old
    clients keep working; batch numbers are never guessed later).
    """
    issue_id = clean_issue_id(issue_id)
    qty = parse_positive_int(amount, "amount")
    batch = clean_batch_no(batch_no)
    idem = f"stockin:{idempotency_key}" if idempotency_key else f"stockin:auto:{uuid.uuid4().hex}"

    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
        if row is None:
            if not publication_id:
                conn.execute("ROLLBACK")
                raise rules_service.NotFoundError("issue")
            pub = conn.execute(
                "SELECT 1 FROM publications WHERE id = ?", (str(publication_id),)
            ).fetchone()
            if pub is None:
                conn.execute("ROLLBACK")
                raise rules_service.NotFoundError("publication")
            ts0 = now_iso()
            conn.execute(
                """
                INSERT INTO issues (id, publication_id, label, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (issue_id, str(publication_id), (label or issue_id)[:200], ts0, ts0),
            )

        if idempotency_key:
            prior = conn.execute(
                "SELECT 1 FROM stock_movements WHERE idem_key = ?", (idem,)
            ).fetchone()
            if prior is not None:
                conn.execute("COMMIT")
                return issue_representation(conn, issue_id), True

        ts = now_iso()
        updated = conn.execute(
            """
            UPDATE issues
            SET total_units = total_units + ?, updated_at = ?
            WHERE id = ?
            """,
            (qty, ts, issue_id),
        )
        if updated.rowcount != 1:  # pragma: no cover - guarded by SELECT above
            raise OrderError(500, "stock_update_failed", "could not record stock")
        if batch is not None:
            conn.execute(
                """
                INSERT INTO issue_batches (
                    issue_id, batch_no, total_units, quarantined_units,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 0, ?, ?)
                ON CONFLICT(issue_id, batch_no) DO UPDATE SET
                    total_units = total_units + excluded.total_units,
                    updated_at = excluded.updated_at
                """,
                (issue_id, batch, qty, ts, ts),
            )
        conn.execute(
            """
            INSERT INTO stock_movements (
                idem_key, issue_id, batch_no, delta_total, delta_reserved,
                delta_shipped, delta_quarantined, reason, created_at
            ) VALUES (?, ?, ?, ?, 0, 0, 0, ?, ?)
            """,
            (idem, issue_id, batch, qty, note or "warehouse_stock_in", ts),
        )
        conn.execute("COMMIT")
    except rules_service.ApiError:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    except sqlite3.IntegrityError:
        # Concurrent same idempotency key: replay the resulting state.
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        return issue_representation(conn, issue_id), True
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return issue_representation(conn, issue_id), False


def list_movements(conn: sqlite3.Connection, limit: int = 200) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM stock_movements ORDER BY id DESC LIMIT ?", (max(1, min(limit, 1000)),)
    ).fetchall()
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# Rule checks
# ---------------------------------------------------------------------------


def effective_allowed(
    conn: sqlite3.Connection, publication_id: str, region_code: str
) -> bool:
    _, states = rules_service._load_state(conn, publication_id)
    if region_code not in states:
        raise OrderError(422, "unknown_region", f"unknown region: {region_code}")
    return bool(states[region_code]["effective_allowed"])


def check_lines_distribution(
    conn: sqlite3.Connection,
    region_code: str,
    resolved_lines: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return violations for publications not currently allowed in region."""
    violations: list[dict[str, Any]] = []
    checked: set[str] = set()
    for line in resolved_lines:
        pub_id = line["publication_id"]
        if pub_id in checked:
            continue
        checked.add(pub_id)
        try:
            allowed = effective_allowed(conn, pub_id, region_code)
        except rules_service.NotFoundError:
            violations.append(
                {
                    "publication_id": pub_id,
                    "allowed": False,
                    "reason": "publication_not_found",
                }
            )
            continue
        if not allowed:
            violations.append(
                {
                    "publication_id": pub_id,
                    "region_code": region_code,
                    "allowed": False,
                    "reason": "distribution_stopped",
                }
            )
    return violations


# ---------------------------------------------------------------------------
# Order creation / query
# ---------------------------------------------------------------------------


def _resolve_lines_for_write(
    conn: sqlite3.Connection, lines: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    resolved: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line in lines:
        issue_id = line.get("issue_id")
        if issue_id is None:
            row = conn.execute(
                """
                SELECT id FROM issues
                WHERE publication_id = ? AND (label = ? OR id = ?)
                """,
                (
                    line["publication_id"],
                    line["issue_label"],
                    line["issue_label"],
                ),
            ).fetchone()
            if row is None:
                raise OrderError(
                    422,
                    "unknown_issue",
                    f"no issue with publication_id={line['publication_id']!r} "
                    f"and label={line['issue_label']!r}",
                )
            issue_id = row["id"]
        if issue_id in seen:
            raise OrderError(422, "duplicate_issue_line", f"duplicate issue {issue_id}")
        seen.add(issue_id)

        row = conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
        if row is None:
            raise OrderError(422, "unknown_issue", f"unknown issue: {issue_id}")
        resolved.append(
            {
                "issue_id": issue_id,
                "publication_id": row["publication_id"],
                "quantity": int(line["quantity"]),
                "issue_row": row,
            }
        )
    return resolved


def create_order(
    conn: sqlite3.Connection,
    order_no: str,
    region_code: str,
    raw_lines: list[dict[str, Any]],
    consignment: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Create + reserve, or replay/conflict on duplicate order_no.

    Returns (representation, created).  Same order_no + same content replays
    the original order; same order_no + different content -> 409.

    ``consignment`` is ``None`` for an ordinary order, or
    ``{"store_code": str, "prices": {issue_id: cents}}``.  The store and the
    per-issue unit prices are fixed at order time and are part of the
    idempotency content, so same-number retries compare them too.  Existing
    ordinary orders are never turned into consignment orders.
    """
    from . import consignment_service as consign

    order_no = clean_order_no(order_no)
    if not region_code or not str(region_code).strip():
        raise OrderError(422, "invalid_region", "region_code is required")
    region_code = str(region_code).strip().upper()
    lines = normalize_lines(raw_lines)
    is_consignment = bool(consignment)
    if is_consignment:
        store_code = consign.clean_store_code(consignment.get("store_code"))
        raw_prices = consignment.get("prices") or {}
        if not isinstance(raw_prices, dict) or not raw_prices:
            raise OrderError(
                422,
                "missing_consignment_price",
                "every order line needs a positive integer consignment "
                "unit price in cents",
            )
        consignment_prices = {
            str(issue_id): parse_positive_int(price, "unit_price_cents")
            for issue_id, price in raw_prices.items()
        }

    conn.execute("BEGIN IMMEDIATE")
    try:
        region = conn.execute(
            "SELECT 1 FROM regions WHERE code = ?", (region_code,)
        ).fetchone()
        if region is None:
            conn.execute("ROLLBACK")
            raise OrderError(422, "unknown_region", f"unknown region: {region_code}")

        # Resolve publication+label references and validate issue existence
        # before content hashing so equivalent submissions hash identically.
        resolved = _resolve_lines_for_write(conn, lines)
        hash_input_lines = [
            {"issue_id": line["issue_id"], "quantity": line["quantity"]}
            for line in resolved
        ]
        if is_consignment:
            resolved_issue_ids = {line["issue_id"] for line in resolved}
            missing = sorted(resolved_issue_ids - set(consignment_prices))
            if missing:
                conn.execute("ROLLBACK")
                raise OrderError(
                    422,
                    "missing_consignment_price",
                    "every order line needs a positive integer consignment "
                    "unit price in cents",
                    {"issues_without_price": missing},
                )
            extra = sorted(set(consignment_prices) - resolved_issue_ids)
            if extra:
                conn.execute("ROLLBACK")
                raise OrderError(
                    422,
                    "unexpected_consignment_price",
                    "consignment prices may only name issues present in the order",
                    {"extra_price_issues": extra},
                )
            canonical, request_hash = consign.canonical_consignment_order(
                region_code, hash_input_lines, store_code, consignment_prices
            )
        else:
            canonical, request_hash = canonical_content(
                region_code, hash_input_lines
            )

        existing = conn.execute(
            "SELECT * FROM replenishment_orders WHERE order_no = ?", (order_no,)
        ).fetchone()
        if existing is not None:
            if existing["request_hash"] != request_hash:
                conn.execute("ROLLBACK")
                raise OrderError(
                    409,
                    "order_content_conflict",
                    "order_no was already submitted with different content",
                    {
                        "order_no": order_no,
                        "original_request": json.loads(existing["request_json"]),
                    },
                )
            conn.execute("COMMIT")
            return get_order(conn, order_no), False
        existing_consignment = conn.execute(
            "SELECT 1 FROM consignment_orders WHERE order_no = ?", (order_no,)
        ).fetchone()
        if existing_consignment is not None and not is_consignment:
            conn.execute("ROLLBACK")
            raise OrderError(
                409,
                "order_content_conflict",
                "order_no already exists as a consignment order",
                {"order_no": order_no},
            )

        # Whole-order acceptance: every line must currently have enough
        # *healthy* stock.  Recalled copies are already quarantined and new
        # orders can never draw on them.
        stock_shortfalls: list[dict[str, Any]] = []
        for line in resolved:
            row = line["issue_row"]
            available = (
                int(row["total_units"])
                - int(row["reserved_units"])
                - int(row["shipped_units"])
                - int(row["quarantined_units"])
            )
            if available < line["quantity"]:
                stock_shortfalls.append(
                    {
                        "issue_id": line["issue_id"],
                        "requested": line["quantity"],
                        "available": available,
                        "reason": "insufficient_stock",
                    }
                )

        rule_violations = check_lines_distribution(conn, region_code, resolved)

        if stock_shortfalls or rule_violations:
            conn.execute("ROLLBACK")
            reasons: list[str] = []
            if stock_shortfalls:
                reasons.append("insufficient_stock")
            if rule_violations:
                reasons.append("distribution_not_allowed")
            raise OrderError(
                409,
                "order_not_acceptable",
                "order rejected: every line needs stock and current "
                "distribution permission in the receiving region",
                {
                    "reasons": reasons,
                    "stock": stock_shortfalls,
                    "rules": rule_violations,
                },
            )

        ts = now_iso()
        conn.execute(
            """
            INSERT INTO replenishment_orders (
                order_no, region_code, request_hash, request_json,
                status, carrier_state, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'idle', ?, ?)
            """,
            (
                order_no,
                region_code,
                request_hash,
                canonical,
                STATUS_RESERVED,
                ts,
                ts,
            ),
        )
        for line in resolved:
            conn.execute(
                """
                INSERT INTO order_lines (order_no, issue_id, publication_id, quantity)
                VALUES (?, ?, ?, ?)
                """,
                (
                    order_no,
                    line["issue_id"],
                    line["publication_id"],
                    line["quantity"],
                ),
            )
            updated = conn.execute(
                """
                UPDATE issues
                SET reserved_units = reserved_units + ?, updated_at = ?
                WHERE id = ?
                  AND total_units - reserved_units - shipped_units
                      - quarantined_units >= ?
                """,
                (line["quantity"], ts, line["issue_id"], line["quantity"]),
            )
            if updated.rowcount != 1:
                # Defensive: the availability check above + write lock make
                # this unreachable, but never reserve without stock.
                raise OrderError(
                    409,
                    "insufficient_stock",
                    f"issue {line['issue_id']} lost available stock",
                )
            conn.execute(
                """
                INSERT INTO stock_movements (
                    idem_key, issue_id, batch_no, delta_total, delta_reserved,
                    delta_shipped, delta_quarantined, reason, ref_order_no,
                    created_at
                ) VALUES (?, ?, NULL, 0, ?, 0, 0, 'order_reserve', ?, ?)
                """,
                (
                    f"{order_no}:reserve:{line['issue_id']}",
                    line["issue_id"],
                    line["quantity"],
                    order_no,
                    ts,
                ),
            )

        if is_consignment:
            # Store and unit prices are fixed with the order and never change
            # afterwards (not even after settlement or price-list updates).
            conn.execute(
                """
                INSERT INTO consignment_orders (
                    order_no, store_code, created_at, updated_at
                ) VALUES (?, ?, ?, ?)
                """,
                (order_no, store_code, ts, ts),
            )
            for line in resolved:
                conn.execute(
                    """
                    INSERT INTO consignment_prices (
                        order_no, issue_id, unit_price_cents
                    ) VALUES (?, ?, ?)
                    """,
                    (
                        order_no,
                        line["issue_id"],
                        consignment_prices[line["issue_id"]],
                    ),
                )
        conn.execute("COMMIT")
    except rules_service.ApiError:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    return get_order(conn, order_no), True


def _fetch_order_row(conn: sqlite3.Connection, order_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM replenishment_orders WHERE order_no = ?", (order_no,)
    ).fetchone()
    if row is None:
        raise rules_service.NotFoundError("order")
    return row


def get_order(conn: sqlite3.Connection, order_no: str) -> dict[str, Any]:
    row = _fetch_order_row(conn, order_no)
    return represent_order(conn, row)


def represent_order(
    conn: sqlite3.Connection, row: sqlite3.Row
) -> dict[str, Any]:
    order_no = row["order_no"]
    line_rows = conn.execute(
        """
        SELECT ol.issue_id, ol.publication_id, ol.quantity,
               i.label, i.total_units, i.reserved_units, i.shipped_units,
               i.quarantined_units
        FROM order_lines ol
        JOIN issues i ON i.id = ol.issue_id
        WHERE ol.order_no = ?
        ORDER BY ol.issue_id
        """,
        (order_no,),
    ).fetchall()

    allocation_rows = conn.execute(
        """
        SELECT sa.issue_id, sa.batch_no, sa.quantity, sa.recall_id,
               sa.shipped_units, sa.returned_units,
               (SELECT 1 FROM recalls r
                WHERE r.issue_id = sa.issue_id AND r.batch_no = sa.batch_no
                LIMIT 1) AS batch_recalled
        FROM shipment_allocations sa
        WHERE sa.order_no = ?
        ORDER BY sa.issue_id, sa.batch_no IS NULL, sa.batch_no
        """,
        (order_no,),
    ).fetchall()
    allocations_by_issue: dict[str, list[dict[str, Any]]] = {}
    for ar in allocation_rows:
        allocations_by_issue.setdefault(ar["issue_id"], []).append(
            {
                "batch_no": ar["batch_no"],
                "quantity": int(ar["quantity"]),
                "recalled": ar["recall_id"] is not None
                or ar["batch_recalled"] is not None,
                "shipped": int(ar["shipped_units"]),
                "returned": int(ar["returned_units"]),
            }
        )

    lines: list[dict[str, Any]] = []
    total_qty = 0
    for lr in line_rows:
        qty = int(lr["quantity"])
        total_qty += qty
        total = int(lr["total_units"])
        reserved = int(lr["reserved_units"])
        shipped = int(lr["shipped_units"])
        quarantined = int(lr["quarantined_units"])
        available = max(0, total - reserved - shipped - quarantined)
        status = row["status"]
        if status == STATUS_SHIPPED:
            order_reserved, order_shipped = 0, qty
        elif status == STATUS_CANCELED:
            order_reserved, order_shipped = 0, 0
        else:
            order_reserved, order_shipped = qty, 0
        allocations = allocations_by_issue.get(lr["issue_id"], [])
        lines.append(
            {
                "issue_id": lr["issue_id"],
                "id": lr["issue_id"],
                "publication_id": lr["publication_id"],
                "label": lr["label"],
                "quantity": qty,
                "qty": qty,
                "ordered_quantity": qty,
                "order_reserved": order_reserved,
                "order_shipped": order_shipped,
                # Packing decided at first shipment acceptance; empty until
                # the shipment is accepted (never guessed for old orders).
                "batches": allocations,
                "allocations": allocations,
                # The issue's current global (shared-across-regions) counts.
                "available": available,
                "reserved": reserved,
                "shipped": shipped,
                "quarantined": quarantined,
                "issue_available": available,
                "issue_reserved": reserved,
                "issue_shipped": shipped,
                "issue_quarantined": quarantined,
                "issue": {
                    "issue_id": lr["issue_id"],
                    "total": total,
                    "available": available,
                    "reserved": reserved,
                    "shipped": shipped,
                    "quarantined": quarantined,
                },
            }
        )

    rule_check = None
    if row["rule_check_json"]:
        try:
            rule_check = json.loads(row["rule_check_json"])
        except (TypeError, ValueError):  # pragma: no cover
            rule_check = None

    consignment_row = conn.execute(
        "SELECT * FROM consignment_orders WHERE order_no = ?", (order_no,)
    ).fetchone()
    consignment_info = None
    if consignment_row is not None:
        price_rows = conn.execute(
            "SELECT issue_id, unit_price_cents FROM consignment_prices "
            "WHERE order_no = ?",
            (order_no,),
        ).fetchall()
        prices = {
            price_row["issue_id"]: int(price_row["unit_price_cents"])
            for price_row in price_rows
        }
        consignment_info = {
            "is_consignment": True,
            "store_code": consignment_row["store_code"],
            "store": consignment_row["store_code"],
            "prices": prices,
            "unit_price_cents": prices,
        }
        # Surface the fixed price on each matching order line too.
        for line in lines:
            if line["issue_id"] in prices:
                line["consignment_unit_price_cents"] = prices[line["issue_id"]]

    status = row["status"]
    waybill = row["waybill_no"]
    return {
        "order_no": order_no,
        "order_id": order_no,
        "order_number": order_no,
        "id": order_no,
        "region_code": row["region_code"],
        "region": row["region_code"],
        "status": status,
        "state": status,
        "order_status": status,
        "cancelled": status == STATUS_CANCELED,  # British spelling alias
        "canceled": status == STATUS_CANCELED,
        "shipped": status == STATUS_SHIPPED,
        "dispatched": status == STATUS_SHIPPED,
        "ship_accepted": row["accepted_at"] is not None,
        "accepted": row["accepted_at"] is not None,
        "cancel_requested": bool(row["cancel_requested"]),
        "cancel_kind": row["cancel_kind"],
        "resolution": row["cancel_kind"] if status == STATUS_CANCELED else None,
        "carrier_state": row["carrier_state"],
        "carrier": {
            "state": row["carrier_state"],
            "waybill_no": waybill,
            "waybill": waybill,
            "tracking_no": waybill,
            "tracking_number": waybill,
        },
        "waybill_no": waybill,
        "waybill": waybill,
        "tracking_no": waybill,
        "tracking_number": waybill,
        "rule_check": rule_check,
        "last_rule_check": rule_check,
        "blocked": (
            rule_check
            if rule_check and rule_check.get("allowed") is False
            else None
        ),
        "last_carrier_error": row["last_carrier_error"],
        "consignment": consignment_info,
        "is_consignment": consignment_info is not None,
        "lines": lines,
        "items": lines,
        "totals": {"lines": len(lines), "quantity": total_qty, "copies": total_qty},
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "accepted_at": row["accepted_at"],
        "finalized_at": row["finalized_at"],
    }


def list_orders(
    conn: sqlite3.Connection,
    status: str | None = None,
    region: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        if status in ("cancelled",):
            status = STATUS_CANCELED
        clauses.append("status = ?")
        params.append(status)
    if region:
        clauses.append("region_code = ?")
        params.append(region)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM replenishment_orders{where} ORDER BY created_at, order_no",
        params,
    ).fetchall()
    return [represent_order(conn, row) for row in rows]


# ---------------------------------------------------------------------------
# Shipment acceptance + carrier settlement
# ---------------------------------------------------------------------------


def prepare_ship(conn: sqlite3.Connection, order_no: str) -> dict[str, Any]:
    """Validate + rule-check + mark accepted. Commits before carrier I/O."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _fetch_order_row(conn, order_no)
        status = row["status"]

        if status == STATUS_SHIPPED:
            conn.execute("COMMIT")
            return {"action": "return", "reason": "already_shipped"}
        if status == STATUS_CANCELED:
            conn.execute("ROLLBACK")
            raise OrderError(
                409,
                "order_canceled",
                "cannot ship a canceled order",
                {"order": represent_order(conn, row)},
            )

        if status == STATUS_RESERVED:
            line_rows = conn.execute(
                "SELECT DISTINCT publication_id FROM order_lines WHERE order_no = ?",
                (order_no,),
            ).fetchall()
            publications = [r["publication_id"] for r in line_rows]
            violations = check_lines_distribution(
                conn, row["region_code"],
                [{"publication_id": p} for p in publications],
            )
            ts = now_iso()
            if violations:
                check_json = json.dumps(
                    {"checked_at": ts, "allowed": False, "violations": violations},
                    ensure_ascii=False,
                )
                conn.execute(
                    """
                    UPDATE replenishment_orders
                    SET rule_check_json = ?, updated_at = ?
                    WHERE order_no = ?
                    """,
                    (check_json, ts, order_no),
                )
                conn.execute("COMMIT")
                raise OrderError(
                    409,
                    "ship_blocked_by_rules",
                    "first shipment check found a publication that is not "
                    "currently distributable in the receiving region; "
                    "nothing was handed to the carrier and the reservation "
                    "is retained",
                    {"violations": violations, "retry": "ship again later or cancel"},
                )

            # Freeze the packing at first acceptance: the batches/units used
            # never change afterwards, and a recalled batch is excluded.
            all_lines = conn.execute(
                "SELECT issue_id, quantity FROM order_lines WHERE order_no = ? "
                "ORDER BY issue_id",
                (order_no,),
            ).fetchall()
            try:
                for lr in all_lines:
                    issue_row = conn.execute(
                        "SELECT * FROM issues WHERE id = ?", (lr["issue_id"],)
                    ).fetchone()
                    _allocate_healthy_batches(
                        conn, order_no, issue_row, int(lr["quantity"]), ts
                    )
            except OrderError as exc:
                conn.execute("ROLLBACK")
                raise exc

            check_json = json.dumps(
                {"checked_at": ts, "allowed": True, "publications": publications},
                ensure_ascii=False,
            )
            conn.execute(
                """
                UPDATE replenishment_orders
                SET status = ?, accepted_at = ?, rule_check_json = ?,
                    carrier_state = 'ship_pending',
                    last_carrier_error = NULL, updated_at = ?
                WHERE order_no = ? AND status = ?
                """,
                (
                    STATUS_ACCEPTED,
                    ts,
                    check_json,
                    ts,
                    order_no,
                    STATUS_RESERVED,
                ),
            )
            conn.execute("COMMIT")
            return {"action": "dispatch_ship"}

        # status == accepted: an already-accepted shipment is not re-judged by
        # later rule changes and its frozen packing is replayed as-is; just
        # make another idempotent carrier attempt.
        conn.execute(
            """
            UPDATE replenishment_orders
            SET carrier_state = 'ship_pending', updated_at = ?
            WHERE order_no = ?
            """,
            (now_iso(), order_no),
        )
        conn.execute("COMMIT")
        return {"action": "dispatch_ship"}
    except rules_service.ApiError:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def request_shipment(conn: sqlite3.Connection, order_no: str) -> dict[str, Any]:
    order_no = clean_order_no(order_no)
    prepare_ship(conn, order_no)  # raises blocked / canceled
    outcome = get_gateway().ship(order_no)
    settle_carrier_outcome(conn, order_no, outcome)
    rep = get_order(conn, order_no)
    if rep["status"] == STATUS_CANCELED:
        # A competing cancellation reached the carrier decision first.
        raise OrderError(
            409,
            "order_canceled_by_carrier",
            "carrier confirmed cancellation before this shipment; "
            "reservation has been released",
            {"order": rep},
        )
    return rep


def prepare_cancel(conn: sqlite3.Connection, order_no: str) -> dict[str, Any]:
    """Direct release before acceptance; otherwise arm carrier cancellation."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _fetch_order_row(conn, order_no)
        status = row["status"]
        ts = now_iso()

        if status == STATUS_CANCELED:
            conn.execute("COMMIT")
            return {"action": "return", "reason": "already_canceled"}

        if status == STATUS_SHIPPED:
            conn.execute("ROLLBACK")
            raise OrderError(
                409,
                "order_already_shipped",
                "order was already shipped; cancellation is too late",
                {"order": represent_order(conn, row)},
            )

        if status == STATUS_RESERVED:
            cur = conn.execute(
                """
                UPDATE replenishment_orders
                SET status = ?, cancel_kind = 'direct',
                    carrier_state = 'canceled', cancel_requested = 1,
                    finalized_at = ?, updated_at = ?
                WHERE order_no = ? AND status = ?
                """,
                (STATUS_CANCELED, ts, ts, order_no, STATUS_RESERVED),
            )
            if cur.rowcount != 1:  # pragma: no cover - lock serializes this
                raise OrderError(409, "cancel_failed", "order changed concurrently")
            line_rows = conn.execute(
                "SELECT issue_id, quantity FROM order_lines WHERE order_no = ?",
                (order_no,),
            ).fetchall()
            for lr in line_rows:
                qty = int(lr["quantity"])
                updated = conn.execute(
                    """
                    UPDATE issues
                    SET reserved_units = reserved_units - ?, updated_at = ?
                    WHERE id = ? AND reserved_units >= ?
                    """,
                    (qty, ts, lr["issue_id"], qty),
                )
                if updated.rowcount != 1:
                    raise OrderError(
                        500, "stock_invariant_violation",
                        f"reserved count for issue {lr['issue_id']} is below order",
                    )
                conn.execute(
                    """
                    INSERT INTO stock_movements (
                        idem_key, issue_id, delta_total, delta_reserved,
                        delta_shipped, reason, ref_order_no, created_at
                    ) VALUES (?, ?, 0, ?, 0, 'order_cancel_direct', ?, ?)
                    """,
                    (
                        f"{order_no}:direct_cancel:{lr['issue_id']}",
                        lr["issue_id"],
                        -qty,
                        order_no,
                        ts,
                    ),
                )
            conn.execute("COMMIT")
            return {"action": "direct_canceled"}

        # accepted: cancellation has to be adjudicated by the carrier.
        conn.execute(
            """
            UPDATE replenishment_orders
            SET cancel_requested = 1, carrier_state = 'cancel_pending',
                updated_at = ?
            WHERE order_no = ?
            """,
            (ts, order_no),
        )
        conn.execute("COMMIT")
        return {"action": "dispatch_cancel"}
    except rules_service.ApiError:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def request_cancellation(conn: sqlite3.Connection, order_no: str) -> dict[str, Any]:
    order_no = clean_order_no(order_no)
    prep = prepare_cancel(conn, order_no)
    if prep["action"] == "dispatch_cancel":
        outcome = get_gateway().cancel(order_no)
        settle_carrier_outcome(conn, order_no, outcome)
    rep = get_order(conn, order_no)
    if rep["status"] == STATUS_SHIPPED:
        # Carrier had already confirmed shipment (possibly via a response
        # that was lost); the late cancellation receives that same result.
        raise OrderError(
            409,
            "order_already_shipped",
            "carrier already confirmed shipment with a unique waybill",
            {"order": rep},
        )
    return rep


def settle_carrier_outcome(
    conn: sqlite3.Connection, order_no: str, outcome: CarrierOutcome
) -> tuple[dict[str, Any], bool]:
    """Apply a definitive carrier decision exactly once.

    Returns ``(representation, transitioned_here)``.  Non-decisions are
    recorded as the last error but never change status or stock: timeout /
    dropped response / one empty query are not cancellation.
    """
    if not outcome.is_decision:
        if outcome.error:
            conn.execute(
                "UPDATE replenishment_orders SET last_carrier_error = ?, updated_at = ? "
                "WHERE order_no = ?",
                (outcome.error[:500], now_iso(), order_no),
            )
        return get_order(conn, order_no), False

    decision = outcome.decision or outcome.kind
    waybill = outcome.waybill_no

    conn.execute("BEGIN IMMEDIATE")
    try:
        row = _fetch_order_row(conn, order_no)
        status = row["status"]

        if status in TERMINAL_STATUSES:
            # Repeated/late verdict: books already settled exactly once.
            conn.execute("COMMIT")
            return represent_order(conn, row), False

        if status != STATUS_ACCEPTED:
            # We only dispatch to the carrier after reaching 'accepted'.
            # Never let a stray verdict mutate a directly-canceled/reserved
            # order's books.
            conn.execute("ROLLBACK")
            return represent_order(conn, row), False

        ts = now_iso()
        line_rows = conn.execute(
            "SELECT issue_id, quantity FROM order_lines WHERE order_no = ?",
            (order_no,),
        ).fetchall()

        if decision == STATUS_SHIPPED:
            final_waybill = waybill or row["waybill_no"] or generate_waybill_no()
            cur = conn.execute(
                """
                UPDATE replenishment_orders
                SET status = 'shipped', carrier_state = 'shipped',
                    waybill_no = ?, finalized_at = ?, updated_at = ?,
                    last_carrier_error = NULL
                WHERE order_no = ? AND status = 'accepted'
                """,
                (final_waybill, ts, ts, order_no),
            )
            if cur.rowcount != 1:  # pragma: no cover - lock + WHERE guard
                raise OrderError(409, "settle_conflict", "order changed during settlement")

            # Actual batch shipment record: the original carrier verdict and
            # the packing frozen at acceptance are the source of truth.
            conn.execute(
                """
                INSERT INTO shipments (order_no, waybill_no, region_code, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(order_no) DO NOTHING
                """,
                (order_no, final_waybill, row["region_code"], ts),
            )
            allocation_sums: dict[str, int] = {}
            for alloc in _allocation_rows(conn, order_no):
                qty = int(alloc["quantity"])
                allocation_sums[alloc["issue_id"]] = (
                    allocation_sums.get(alloc["issue_id"], 0) + qty
                )
                conn.execute(
                    """
                    UPDATE shipment_allocations
                    SET shipped_units = ?, updated_at = ?
                    WHERE order_no = ? AND issue_id = ? AND batch_no IS ?
                    """,
                    (
                        qty,
                        ts,
                        order_no,
                        alloc["issue_id"],
                        alloc["batch_no"],
                    ),
                )
            for lr in line_rows:
                qty = int(lr["quantity"])
                updated = conn.execute(
                    """
                    UPDATE issues
                    SET reserved_units = reserved_units - ?,
                        shipped_units = shipped_units + ?,
                        updated_at = ?
                    WHERE id = ? AND reserved_units >= ?
                    """,
                    (qty, qty, ts, lr["issue_id"], qty),
                )
                if updated.rowcount != 1:
                    raise OrderError(
                        500, "stock_invariant_violation",
                        f"reserved count for issue {lr['issue_id']} is below order",
                    )
                conn.execute(
                    """
                    INSERT INTO stock_movements (
                        idem_key, issue_id, batch_no, delta_total,
                        delta_reserved, delta_shipped, delta_quarantined,
                        reason, ref_order_no, created_at
                    ) VALUES (?, ?, NULL, 0, ?, ?, 0, 'ship_finalized', ?, ?)
                    """,
                    (
                        f"{order_no}:ship:{lr['issue_id']}",
                        lr["issue_id"],
                        -qty,
                        qty,
                        order_no,
                        ts,
                    ),
                )
        else:  # carrier-adjudicated cancellation
            cur = conn.execute(
                """
                UPDATE replenishment_orders
                SET status = 'canceled', cancel_kind = 'carrier',
                    carrier_state = 'canceled', finalized_at = ?,
                    updated_at = ?, last_carrier_error = NULL
                WHERE order_no = ? AND status = 'accepted'
                """,
                (ts, ts, order_no),
            )
            if cur.rowcount != 1:  # pragma: no cover
                raise OrderError(409, "settle_conflict", "order changed during settlement")
            for lr in line_rows:
                qty = int(lr["quantity"])
                # Recalled copies that were already locked into this accepted
                # shipment go into quarantine; the rest simply releases.
                _quarantine_released_allocations(conn, order_no, lr["issue_id"], ts)
                updated = conn.execute(
                    """
                    UPDATE issues
                    SET reserved_units = reserved_units - ?, updated_at = ?
                    WHERE id = ? AND reserved_units >= ?
                    """,
                    (qty, ts, lr["issue_id"], qty),
                )
                if updated.rowcount != 1:
                    raise OrderError(
                        500, "stock_invariant_violation",
                        f"reserved count for issue {lr['issue_id']} is below order",
                    )
                conn.execute(
                    """
                    INSERT INTO stock_movements (
                        idem_key, issue_id, batch_no, delta_total,
                        delta_reserved, delta_shipped, delta_quarantined,
                        reason, ref_order_no, created_at
                    ) VALUES (?, ?, NULL, 0, ?, 0, 0, 'cancel_carrier', ?, ?)
                    """,
                    (
                        f"{order_no}:carrier_cancel:{lr['issue_id']}",
                        lr["issue_id"],
                        -qty,
                        order_no,
                        ts,
                    ),
                )
            conn.execute(
                "DELETE FROM shipment_allocations WHERE order_no = ?", (order_no,)
            )

        conn.execute("COMMIT")
    except rules_service.ApiError:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise

    return get_order(conn, order_no), True


# ---------------------------------------------------------------------------
# Recovery / reconciliation after timeouts, response loss or restarts
# ---------------------------------------------------------------------------


def recover_one(conn: sqlite3.Connection, order_no: str) -> dict[str, Any]:
    order_no = clean_order_no(order_no)
    row = conn.execute(
        "SELECT * FROM replenishment_orders WHERE order_no = ?", (order_no,)
    ).fetchone()
    if row is None:
        raise rules_service.NotFoundError("order")

    before_status = row["status"]
    if before_status in TERMINAL_STATUSES:
        return {
            "order_no": order_no,
            "status": before_status,
            "changed": False,
            "detail": "already_final",
        }
    if before_status == STATUS_RESERVED:
        return {
            "order_no": order_no,
            "status": before_status,
            "changed": False,
            "detail": "shipment_not_accepted_yet_nothing_at_carrier",
        }

    gateway = get_gateway()

    # 1. The carrier's own record is the source of truth. A response may have
    #    been dropped after the carrier committed its decision.
    outcome = gateway.query(order_no)
    if outcome.is_decision:
        rep, changed_here = settle_carrier_outcome(conn, order_no, outcome)
        return {
            "order_no": order_no,
            "status": rep["status"],
            "changed": changed_here,
            "source": "carrier_query",
            "waybill_no": rep["waybill_no"],
        }

    # 2. Carrier has no decision yet (404) or could not be reached. When we
    #    positively know it has never decided (404), re-issue the operation
    #    consistent with the latest local intent. Carrier calls are idempotent
    #    by order_no and first-commit-wins, so concurrent recovery is safe.
    if outcome.kind == "unknown" and outcome.http_status == 404:
        if row["cancel_requested"]:
            sent = gateway.cancel(order_no)
            source = "cancel_retry"
        else:
            sent = gateway.ship(order_no)
            source = "ship_retry"
        if sent.is_decision:
            rep, changed_here = settle_carrier_outcome(conn, order_no, sent)
            return {
                "order_no": order_no,
                "status": rep["status"],
                "changed": changed_here,
                "source": source,
                "waybill_no": rep["waybill_no"],
            }
        return {
            "order_no": order_no,
            "status": STATUS_ACCEPTED,
            "changed": False,
            "detail": "carrier_still_uncertain_reservation_kept",
            "error": sent.error,
        }

    return {
        "order_no": order_no,
        "status": STATUS_ACCEPTED,
        "changed": False,
        "detail": "carrier_unreachable_reservation_kept",
        "error": outcome.error,
    }


def recover_due_orders(
    conn: sqlite3.Connection, only_order_no: str | None = None
) -> dict[str, Any]:
    if only_order_no is not None:
        results = [recover_one(conn, only_order_no)]
    else:
        rows = conn.execute(
            "SELECT order_no FROM replenishment_orders "
            "WHERE status = 'accepted' ORDER BY order_no"
        ).fetchall()
        results = [recover_one(conn, row["order_no"]) for row in rows]

    finalized = [r for r in results if r.get("changed")]
    pending = [
        r for r in results
        if not r.get("changed") and r.get("status") == STATUS_ACCEPTED
    ]
    return {
        "checked": len(results),
        "finalized_count": len(finalized),
        "pending_count": len(pending),
        "finalized": finalized,
        "pending": pending,
        "results": results,
    }
