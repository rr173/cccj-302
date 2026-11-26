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
    available = total - reserved - shipped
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
        "available": available,
        "available_units": available,
        "available_quantity": available,
        "available_qty": available,
        "orderable": available,
        "orderable_quantity": available,
        "inventory": {
            "total": total,
            "available": available,
            "reserved": reserved,
            "shipped": shipped,
        },
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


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
) -> tuple[dict[str, Any], bool]:
    """Record replenished copies. Returns (issue, replayed).

    If the issue does not exist but ``publication_id`` is supplied, create
    the issue on the fly (warehouse stock-in commonly names a new period).
    """
    issue_id = clean_issue_id(issue_id)
    qty = parse_positive_int(amount, "amount")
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
        conn.execute(
            """
            INSERT INTO stock_movements (
                idem_key, issue_id, delta_total, delta_reserved, delta_shipped,
                reason, created_at
            ) VALUES (?, ?, ?, 0, 0, ?, ?)
            """,
            (idem, issue_id, qty, note or "warehouse_stock_in", ts),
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
) -> tuple[dict[str, Any], bool]:
    """Create + reserve, or replay/conflict on duplicate order_no.

    Returns (representation, created).  Same order_no + same content replays
    the original order; same order_no + different content -> 409.
    """
    order_no = clean_order_no(order_no)
    if not region_code or not str(region_code).strip():
        raise OrderError(422, "invalid_region", "region_code is required")
    region_code = str(region_code).strip().upper()
    lines = normalize_lines(raw_lines)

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
        canonical, request_hash = canonical_content(region_code, hash_input_lines)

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

        # Whole-order acceptance: every line must currently have enough stock.
        stock_shortfalls: list[dict[str, Any]] = []
        for line in resolved:
            row = line["issue_row"]
            available = (
                int(row["total_units"])
                - int(row["reserved_units"])
                - int(row["shipped_units"])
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
                  AND total_units - reserved_units - shipped_units >= ?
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
                    idem_key, issue_id, delta_total, delta_reserved,
                    delta_shipped, reason, ref_order_no, created_at
                ) VALUES (?, ?, 0, ?, 0, 'order_reserve', ?, ?)
                """,
                (
                    f"{order_no}:reserve:{line['issue_id']}",
                    line["issue_id"],
                    line["quantity"],
                    order_no,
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
               i.label, i.total_units, i.reserved_units, i.shipped_units
        FROM order_lines ol
        JOIN issues i ON i.id = ol.issue_id
        WHERE ol.order_no = ?
        ORDER BY ol.issue_id
        """,
        (order_no,),
    ).fetchall()

    lines: list[dict[str, Any]] = []
    total_qty = 0
    for lr in line_rows:
        qty = int(lr["quantity"])
        total_qty += qty
        total = int(lr["total_units"])
        reserved = int(lr["reserved_units"])
        shipped = int(lr["shipped_units"])
        available = total - reserved - shipped
        status = row["status"]
        if status == STATUS_SHIPPED:
            order_reserved, order_shipped = 0, qty
        elif status == STATUS_CANCELED:
            order_reserved, order_shipped = 0, 0
        else:
            order_reserved, order_shipped = qty, 0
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
                # The issue's current global (shared-across-regions) counts.
                "available": available,
                "reserved": reserved,
                "shipped": shipped,
                "issue_available": available,
                "issue_reserved": reserved,
                "issue_shipped": shipped,
                "issue": {
                    "issue_id": lr["issue_id"],
                    "total": total,
                    "available": available,
                    "reserved": reserved,
                    "shipped": shipped,
                },
            }
        )

    rule_check = None
    if row["rule_check_json"]:
        try:
            rule_check = json.loads(row["rule_check_json"])
        except (TypeError, ValueError):  # pragma: no cover
            rule_check = None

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
        # later rule changes; just make another idempotent carrier attempt.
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
                        idem_key, issue_id, delta_total, delta_reserved,
                        delta_shipped, reason, ref_order_no, created_at
                    ) VALUES (?, ?, 0, ?, ?, 'ship_finalized', ?, ?)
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
                    ) VALUES (?, ?, 0, ?, 0, 'cancel_carrier', ?, ?)
                    """,
                    (
                        f"{order_no}:carrier_cancel:{lr['issue_id']}",
                        lr["issue_id"],
                        -qty,
                        order_no,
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
