"""Consignment (寄售) business: sales reports, corrections, returns, billing.

A consignment order is a normal replenishment order with an extra fixed
store and per-issue unit prices.  Shipping, inventory and recalls keep using
the existing order machinery; this module only tracks *sell-through* and the
money owed per store.

Quantity model per (waybill/order, issue, batch)
-------------------------------------------------
``shipped``        copies physically confirmed out on the waybill
``net_sold``       gross reported sales - corrections - sold returns
``recovered``      physically taken back: warehouse recall returns
                   (``shipment_allocations.returned_units``) plus consignment
                   returns of both kinds
``reportable``     shipped - net_sold - recovered   (never negative)

Invariant enforced inside every mutating ``BEGIN IMMEDIATE`` transaction::

    net_sold + recovered <= shipped

Corrections and sold returns both consume the still-reversible quantity of
the *same original sale line* (a sale can never be reversed more than once).
Unsold returns only consume reportable slack and never touch money; sold
returns reverse the original unit price.  Returned copies never become
reportable or orderable again.

Every document (sale / correction / return / settlement) has its own
business number: identical content retries replay the stored document,
different content for the same number conflicts, and any invalid line makes
the whole document reject (nothing is posted).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any

from . import orders_service as orders
from .database import now_iso

STORE_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
DOC_NO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

SOURCE_SALE = "sale"
SOURCE_CORRECTION = "correction"
SOURCE_SOLD_RETURN = "sold_return"
KIND_UNSOLD = "unsold"
KIND_SOLD = "sold"


class ConsignmentError(orders.OrderError):
    """Same central ApiError type so the existing exception handler renders."""


# ---------------------------------------------------------------------------
# Input cleaning / canonicalization
# ---------------------------------------------------------------------------


def clean_store_code(value: Any) -> str:
    if value is None or not str(value).strip():
        raise ConsignmentError(422, "invalid_store_code", "store_code is required")
    code = str(value).strip()
    if not STORE_CODE_RE.fullmatch(code):
        raise ConsignmentError(
            422,
            "invalid_store_code",
            "store_code must be 1-64 chars: letters, digits, '_', '.', ':' "
            "or '-' starting with a letter or digit",
        )
    return code


def clean_doc_no(value: Any, field: str) -> str:
    if value is None or not str(value).strip():
        raise ConsignmentError(422, f"invalid_{field}", f"{field} is required")
    doc_no = str(value).strip()
    if not DOC_NO_RE.fullmatch(doc_no):
        raise ConsignmentError(
            422,
            f"invalid_{field}",
            f"{field} must be 1-128 chars: letters, digits, '_', '.', ':' or '-'",
        )
    return doc_no


def _canonical(payload: Any) -> tuple[str, str]:
    text = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_consignment_order(
    region_code: str,
    lines: list[dict[str, Any]],
    store_code: str,
    prices: dict[str, int],
) -> tuple[str, str]:
    """Hash including the fixed store and per-issue consignment prices.

    Same-number retries therefore compare the store and every unit price in
    addition to the ordinary order content.
    """
    compact_lines = sorted(
        ((line["issue_id"], int(line["quantity"])) for line in lines),
        key=lambda item: item[0],
    )
    compact_prices = sorted(
        ((issue_id, int(price)) for issue_id, price in prices.items()),
        key=lambda item: item[0],
    )
    return _canonical(
        {
            "region_code": region_code,
            "lines": compact_lines,
            "consignment": {"store_code": store_code, "prices": compact_prices},
        }
    )


def extract_consignment(
    body: dict[str, Any], lines: list[dict[str, Any]]
) -> tuple[str | None, dict[str, int]]:
    """Pull the optional consignment block out of an order request.

    Accepts a nested ``consignment`` object as well as flat top-level fields
    and per-line ``unit_price_cents``.  Returns ``(None, {})`` for an
    ordinary order; an order carrying any consignment signal must be fully
    valid consignment content.
    """
    block = orders.first_key(
        body, "consignment", "consignment_order", "consignmentOrder"
    )
    if not isinstance(block, dict):
        block = {}

    store_code = orders.first_key(
        block, "store_code", "storeCode", "store", "store_id", "storeId"
    ) or orders.first_key(
        body, "store_code", "storeCode", "store_id", "storeId", "store"
    )

    price_map_raw = orders.first_key(
        block, "prices", "unit_prices", "unitPrices", "issue_prices", "issuePrices"
    )
    prices: dict[str, int] = {}
    if isinstance(price_map_raw, dict):
        for raw_issue, raw_price in price_map_raw.items():
            prices[str(raw_issue).strip()] = orders.parse_positive_int(
                raw_price, "unit_price_cents"
            )

    # Per-line price spellings (line.issue_id has been normalized already).
    for line in lines:
        raw_price = orders.first_key(
            line,
            "unit_price_cents",
            "unitPriceCents",
            "unit_price",
            "unitPrice",
            "consignment_price_cents",
            "price_cents",
            "price",
        )
        if raw_price is not None:
            prices[line["issue_id"]] = orders.parse_positive_int(
                raw_price, "unit_price_cents"
            )

    has_signal = bool(block) or store_code is not None or prices
    if not has_signal:
        return None, {}

    store = clean_store_code(store_code)
    issue_ids = [line["issue_id"] for line in lines]
    missing = [issue_id for issue_id in issue_ids if issue_id not in prices]
    if missing:
        raise ConsignmentError(
            422,
            "missing_consignment_price",
            "every order line needs a positive integer consignment unit "
            "price in cents",
            {"issues_without_price": missing},
        )
    extra = sorted(set(prices) - set(issue_ids))
    if extra:
        raise ConsignmentError(
            422,
            "unexpected_consignment_price",
            "consignment prices may only name issues present in the order",
            {"extra_price_issues": extra},
        )
    return store, prices


# ---------------------------------------------------------------------------
# Waybill / order lookups
# ---------------------------------------------------------------------------


def _consignment_order_row(
    conn: sqlite3.Connection, order_no: str
) -> tuple[sqlite3.Row, sqlite3.Row]:
    """Return (order row, consignment row); reject non-consignment orders."""
    order = conn.execute(
        "SELECT * FROM replenishment_orders WHERE order_no = ?", (order_no,)
    ).fetchone()
    if order is None:
        raise orders.rules_service.NotFoundError("order")
    consignment = conn.execute(
        "SELECT * FROM consignment_orders WHERE order_no = ?", (order_no,)
    ).fetchone()
    if consignment is None:
        raise ConsignmentError(
            409,
            "not_a_consignment_order",
            "consignment operations require a consignment order",
            {"order_no": order_no},
        )
    return order, consignment


def _resolve_waybill(
    conn: sqlite3.Connection,
    waybill_no: str | None,
    order_no: str | None,
) -> tuple[str, str]:
    """Resolve (order_no, waybill_no) from either identifier.

    A supplied order that has not shipped is resolved to its order so callers
    can distinguish "unshipped consignment" (409) from "unknown" (404).
    """
    if waybill_no:
        waybill_no = str(waybill_no).strip()
        shipment = conn.execute(
            "SELECT * FROM shipments WHERE waybill_no = ?", (waybill_no,)
        ).fetchone()
        if shipment is None:
            raise ConsignmentError(
                404, "unknown_waybill", f"no shipped waybill {waybill_no}"
            )
        if order_no and shipment["order_no"] != clean_doc_no(order_no, "order_no"):
            raise ConsignmentError(
                409,
                "waybill_order_mismatch",
                "waybill_no and order_no refer to different shipments",
            )
        return shipment["order_no"], waybill_no
    if order_no:
        order_no = clean_doc_no(order_no, "order_no")
        order = conn.execute(
            "SELECT order_no, waybill_no FROM replenishment_orders "
            "WHERE order_no = ?",
            (order_no,),
        ).fetchone()
        if order is None:
            raise orders.rules_service.NotFoundError("order")
        shipment = conn.execute(
            "SELECT * FROM shipments WHERE order_no = ?", (order_no,)
        ).fetchone()
        if shipment is None:
            # Leave the 409 consignment_not_shipped check to the caller,
            # which also verifies the order is a consignment order.
            return order_no, ""
        return order_no, shipment["waybill_no"]
    raise ConsignmentError(
        422, "waybill_required", "waybill_no or order_no is required"
    )


def _require_shipped_consignment(
    conn: sqlite3.Connection,
    waybill_no: str | None,
    order_no: str | None,
) -> tuple[sqlite3.Row, sqlite3.Row]:
    order_no, waybill_no = _resolve_waybill(conn, waybill_no, order_no)
    order, consignment = _consignment_order_row(conn, order_no)
    if order["status"] != orders.STATUS_SHIPPED or not waybill_no:
        raise ConsignmentError(
            409,
            "consignment_not_shipped",
            "only carrier-confirmed shipped consignment goods can be reported",
            {"order_no": order_no, "status": order["status"]},
        )
    return order, consignment


def _unit_prices(conn: sqlite3.Connection, order_no: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT issue_id, unit_price_cents FROM consignment_prices WHERE order_no = ?",
        (order_no,),
    ).fetchall()
    return {row["issue_id"]: int(row["unit_price_cents"]) for row in rows}


# ---------------------------------------------------------------------------
# Quantity counters per (order, issue, batch)
# ---------------------------------------------------------------------------


def _allocation_quantity(
    conn: sqlite3.Connection, order_no: str, issue_id: str, batch_no: str | None
) -> int:
    row = conn.execute(
        "SELECT quantity FROM shipment_allocations "
        "WHERE order_no = ? AND issue_id = ? AND batch_no IS ?",
        (order_no, issue_id, batch_no),
    ).fetchone()
    return int(row["quantity"]) if row else 0


def _gross_sold(
    conn: sqlite3.Connection, order_no: str, issue_id: str, batch_no: str | None
) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(csl.quantity), 0) AS qty
        FROM consignment_sale_lines csl
        JOIN consignment_sales cs ON cs.id = csl.sale_id
        WHERE cs.order_no = ? AND csl.issue_id = ? AND csl.batch_no IS ?
        """,
        (order_no, issue_id, batch_no),
    ).fetchone()
    return int(row["qty"])


def _corrected(
    conn: sqlite3.Connection, order_no: str, issue_id: str, batch_no: str | None
) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(ccl.quantity), 0) AS qty
        FROM consignment_correction_lines ccl
        JOIN consignment_corrections cc ON cc.id = ccl.correction_id
        WHERE cc.order_no = ? AND ccl.issue_id = ? AND ccl.batch_no IS ?
        """,
        (order_no, issue_id, batch_no),
    ).fetchone()
    return int(row["qty"])


def _sold_returns(
    conn: sqlite3.Connection, order_no: str, issue_id: str, batch_no: str | None
) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(crl.quantity), 0) AS qty
        FROM consignment_return_lines crl
        JOIN consignment_returns cr ON cr.id = crl.return_id
        WHERE cr.order_no = ? AND crl.issue_id = ? AND crl.batch_no IS ?
          AND crl.kind = 'sold'
        """,
        (order_no, issue_id, batch_no),
    ).fetchone()
    return int(row["qty"])


def _unsold_returns(
    conn: sqlite3.Connection, order_no: str, issue_id: str, batch_no: str | None
) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(crl.quantity), 0) AS qty
        FROM consignment_return_lines crl
        JOIN consignment_returns cr ON cr.id = crl.return_id
        WHERE cr.order_no = ? AND crl.issue_id = ? AND crl.batch_no IS ?
          AND crl.kind = 'unsold'
        """,
        (order_no, issue_id, batch_no),
    ).fetchone()
    return int(row["qty"])


def _recall_returns(
    conn: sqlite3.Connection, order_no: str, issue_id: str, batch_no: str | None
) -> int:
    """Physical copies already accepted through the warehouse recall flow."""
    row = conn.execute(
        "SELECT COALESCE(returned_units, 0) AS qty FROM shipment_allocations "
        "WHERE order_no = ? AND issue_id = ? AND batch_no IS ?",
        (order_no, issue_id, batch_no),
    ).fetchone()
    return int(row["qty"]) if row else 0


def waybill_counters(
    conn: sqlite3.Connection, order_no: str, issue_id: str, batch_no: str | None
) -> dict[str, int]:
    shipped = _allocation_quantity(conn, order_no, issue_id, batch_no)
    gross_sold = _gross_sold(conn, order_no, issue_id, batch_no)
    corrected = _corrected(conn, order_no, issue_id, batch_no)
    sold_rets = _sold_returns(conn, order_no, issue_id, batch_no)
    unsold_rets = _unsold_returns(conn, order_no, issue_id, batch_no)
    recall_rets = _recall_returns(conn, order_no, issue_id, batch_no)
    net_sold = gross_sold - corrected - sold_rets
    recovered = unsold_rets + sold_rets + recall_rets
    reportable = shipped - net_sold - recovered
    return {
        "shipped": shipped,
        "gross_sold": gross_sold,
        "corrected": corrected,
        "sold_returns": sold_rets,
        "unsold_returns": unsold_rets,
        "recall_returns": recall_rets,
        "net_sold": net_sold,
        "recovered": recovered,
        "reportable": reportable,
    }


def _sale_line_reversed(conn: sqlite3.Connection, sale_line_id: int) -> int:
    """Corrections + sold returns already consuming one original sale line."""
    corrected = conn.execute(
        "SELECT COALESCE(SUM(quantity), 0) q "
        "FROM consignment_correction_lines WHERE sale_line_id = ?",
        (sale_line_id,),
    ).fetchone()["q"]
    returned = conn.execute(
        "SELECT COALESCE(SUM(quantity), 0) q FROM consignment_return_lines "
        "WHERE sale_line_id = ? AND kind = 'sold'",
        (sale_line_id,),
    ).fetchone()["q"]
    return int(corrected) + int(returned)


def _clean_lines(
    raw_lines: Any,
    *,
    allow_sale_ref: bool,
) -> list[dict[str, Any]]:
    """Shared line validation; every quantity must be a positive integer."""
    if not isinstance(raw_lines, list) or not raw_lines:
        raise ConsignmentError(
            422, "invalid_lines", "lines must be a non-empty list"
        )
    cleaned: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_lines):
        if not isinstance(raw, dict):
            raise ConsignmentError(
                422, "invalid_lines", f"line {index} must be an object"
            )
        issue_id = orders.clean_issue_id(
            orders.first_key(
                raw, "issue_id", "issueId", "issue", "issue_code", "period"
            )
        )
        batch_no = orders.clean_batch_no(
            orders.first_key(raw, "batch_no", "batchNo", "batch", "print_batch")
        )
        quantity = orders.parse_positive_int(
            orders.first_key(
                raw, "quantity", "qty", "copies", "count", "amount", "units"
            ),
            "quantity",
        )
        item = {
            "issue_id": issue_id,
            "batch_no": batch_no,
            "quantity": quantity,
        }
        if allow_sale_ref:
            item["sale_no"] = orders.first_key(
                raw, "sale_no", "saleNo", "sale_id", "saleId", "original_sale_no"
            )
        cleaned.append(item)
    return cleaned


# ---------------------------------------------------------------------------
# Sales reports (实销单)
# ---------------------------------------------------------------------------


def record_sale(
    conn: sqlite3.Connection,
    sale_no: str | None,
    waybill_no: str | None = None,
    order_no: str | None = None,
    raw_lines: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], bool]:
    sale_no = clean_doc_no(sale_no, "sale_no")
    lines = _clean_lines(raw_lines, allow_sale_ref=False)

    conn.execute("BEGIN IMMEDIATE")
    try:
        order, consignment = _require_shipped_consignment(
            conn, waybill_no, order_no
        )
        order_no = order["order_no"]
        waybill_no = order["waybill_no"]
        store_code = consignment["store_code"]
        prices = _unit_prices(conn, order_no)

        # Whole-document validation: duplicate (issue, batch) lines rejected.
        seen: set[tuple[str, str | None]] = set()
        for line in lines:
            key = (line["issue_id"], line["batch_no"])
            if key in seen:
                raise ConsignmentError(
                    422,
                    "duplicate_sale_line",
                    "duplicate issue/batch line; merge the quantities",
                )
            seen.add(key)
            if line["issue_id"] not in prices:
                raise ConsignmentError(
                    422,
                    "issue_not_on_order",
                    "the waybill did not ship this issue for the store",
                    {
                        "issue_id": line["issue_id"],
                        "order_no": order_no,
                        "store_code": store_code,
                    },
                )
            # The (issue, batch) must be part of the frozen packing of this
            # very waybill; copies cannot be borrowed from another waybill,
            # store or batch.
            shipped = _allocation_quantity(
                conn, order_no, line["issue_id"], line["batch_no"]
            )
            if shipped <= 0:
                raise ConsignmentError(
                    409,
                    "batch_not_on_waybill",
                    "this waybill contains no shipped copies of that "
                    "issue/batch; quantity cannot be borrowed from another "
                    "store, waybill or batch",
                    {
                        "order_no": order_no,
                        "waybill_no": waybill_no,
                        "issue_id": line["issue_id"],
                        "batch_no": line["batch_no"],
                    },
                )

        canonical, content_hash = _canonical(
            {
                "order_no": order_no,
                "waybill_no": waybill_no,
                "store_code": store_code,
                "lines": sorted(
                    [
                        (line["issue_id"], line["batch_no"], line["quantity"])
                        for line in lines
                    ],
                    key=lambda item: (item[0], item[1] or ""),
                ),
            }
        )

        # Idempotency precedes the capacity check so an identical retry of an
        # already-booked sale replays instead of failing on consumed slack.
        existing = conn.execute(
            "SELECT * FROM consignment_sales WHERE sale_no = ?", (sale_no,)
        ).fetchone()
        if existing is not None:
            if existing["content_hash"] != content_hash:
                raise ConsignmentError(
                    409,
                    "sale_content_conflict",
                    "sale_no was already submitted with different content",
                    {"sale_no": sale_no, "original": json.loads(existing["content_json"])},
                )
            conn.execute("COMMIT")
            return get_sale(conn, sale_no), True

        # Capacity check including every line of this document together.
        requested: dict[tuple[str, str | None], int] = {}
        for line in lines:
            key = (line["issue_id"], line["batch_no"])
            requested[key] = requested.get(key, 0) + line["quantity"]
        for (issue_id, batch_no), qty in requested.items():
            counters = waybill_counters(conn, order_no, issue_id, batch_no)
            if qty > counters["reportable"]:
                raise ConsignmentError(
                    409,
                    "sale_exceeds_reportable",
                    "reported sales would exceed the copies still reportable "
                    "on this waybill/issue/batch",
                    {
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
            INSERT INTO consignment_sales (
                sale_no, order_no, waybill_no, store_code,
                content_hash, content_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (sale_no, order_no, waybill_no, store_code, content_hash, canonical, ts),
        )
        sale_id = int(cur.lastrowid)
        for line in lines:
            conn.execute(
                """
                INSERT INTO consignment_sale_lines (
                    sale_id, issue_id, batch_no, quantity,
                    unit_price_cents, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    sale_id,
                    line["issue_id"],
                    line["batch_no"],
                    line["quantity"],
                    prices[line["issue_id"]],
                    ts,
                ),
            )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return get_sale(conn, sale_no), False


def _fetch_sale_row(conn: sqlite3.Connection, sale_no: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM consignment_sales WHERE sale_no = ?", (sale_no,)
    ).fetchone()
    if row is None:
        raise orders.rules_service.NotFoundError("consignment_sale")
    return row


def _sale_line_rows(conn: sqlite3.Connection, sale_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM consignment_sale_lines WHERE sale_id = ? "
        "ORDER BY issue_id, batch_no IS NULL, batch_no, id",
        (sale_id,),
    ).fetchall()


def _sale_line_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "sale_line_id": row["id"],
        "issue_id": row["issue_id"],
        "batch_no": row["batch_no"],
        "quantity": int(row["quantity"]),
        "unit_price_cents": int(row["unit_price_cents"]),
        "amount_cents": int(row["quantity"]) * int(row["unit_price_cents"]),
        "settled": row["settlement_id"] is not None,
        "settlement_id": row["settlement_id"],
    }


def get_sale(conn: sqlite3.Connection, sale_no: str) -> dict[str, Any]:
    row = _fetch_sale_row(conn, sale_no)
    line_rows = _sale_line_rows(conn, row["id"])
    lines = [_sale_line_dict(lr) for lr in line_rows]
    return {
        "sale_id": int(row["id"]),
        "sale_no": row["sale_no"],
        "order_no": row["order_no"],
        "waybill_no": row["waybill_no"],
        "store_code": row["store_code"],
        "lines": lines,
        "total_units": sum(line["quantity"] for line in lines),
        "total_amount_cents": sum(line["amount_cents"] for line in lines),
        "created_at": row["created_at"],
    }


def list_sales(
    conn: sqlite3.Connection,
    store_code: str | None = None,
    order_no: str | None = None,
    waybill_no: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if store_code:
        clauses.append("store_code = ?")
        params.append(store_code)
    if order_no:
        clauses.append("order_no = ?")
        params.append(order_no)
    if waybill_no:
        clauses.append("waybill_no = ?")
        params.append(waybill_no)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"SELECT sale_no FROM consignment_sales{where} ORDER BY id", params
    ).fetchall()
    return [get_sale(conn, row["sale_no"]) for row in rows]


# ---------------------------------------------------------------------------
# Partial corrections (实销更正)
# ---------------------------------------------------------------------------


def record_correction(
    conn: sqlite3.Connection,
    correction_no: str | None,
    sale_no: str | None,
    raw_lines: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], bool]:
    correction_no = clean_doc_no(correction_no, "correction_no")
    sale_no = clean_doc_no(sale_no, "sale_no")
    lines = _clean_lines(raw_lines, allow_sale_ref=False)

    conn.execute("BEGIN IMMEDIATE")
    try:
        sale = _fetch_sale_row(conn, sale_no)
        order_no = sale["order_no"]
        store_code = sale["store_code"]

        # Idempotency check before capacity validation so an identical retry
        # replays even after the reversible quantity was consumed.
        canonical, content_hash = _canonical(
            {
                "sale_no": sale_no,
                "store_code": store_code,
                "lines": sorted(
                    [
                        (line["issue_id"], line["batch_no"], line["quantity"])
                        for line in lines
                    ],
                    key=lambda item: (item[0], item[1] or ""),
                ),
            }
        )
        existing = conn.execute(
            "SELECT * FROM consignment_corrections WHERE correction_no = ?",
            (correction_no,),
        ).fetchone()
        if existing is not None:
            if existing["content_hash"] != content_hash:
                raise ConsignmentError(
                    409,
                    "correction_content_conflict",
                    "correction_no was already submitted with different content",
                    {
                        "correction_no": correction_no,
                        "original": json.loads(existing["content_json"]),
                    },
                )
            conn.execute("COMMIT")
            return get_correction(conn, correction_no), True

        sale_line_rows = _sale_line_rows(conn, sale["id"])
        sale_lines = {
            (lr["issue_id"], lr["batch_no"]): lr for lr in sale_line_rows
        }

        seen: set[tuple[str, str | None]] = set()
        targets: list[tuple[sqlite3.Row, int]] = []
        for line in lines:
            key = (line["issue_id"], line["batch_no"])
            if key in seen:
                raise ConsignmentError(
                    422,
                    "duplicate_correction_line",
                    "duplicate issue/batch line; merge the quantities",
                )
            seen.add(key)
            sale_line = sale_lines.get(key)
            if sale_line is None:
                raise ConsignmentError(
                    422,
                    "correction_line_not_on_sale",
                    "a correction can only reduce an issue/batch line that "
                    "exists on the original sale report",
                    {"sale_no": sale_no, "issue_id": key[0], "batch_no": key[1]},
                )
            # Corrections + sold returns together consume the reversible
            # quantity of this exact original sale line.
            already = _sale_line_reversed(conn, sale_line["id"])
            available = int(sale_line["quantity"]) - already
            if line["quantity"] > available:
                raise ConsignmentError(
                    409,
                    "correction_exceeds_sale",
                    "corrections together with sold returns would reverse "
                    "more copies than the original sale line reported",
                    {
                        "sale_no": sale_no,
                        "issue_id": key[0],
                        "batch_no": key[1],
                        "original_quantity": int(sale_line["quantity"]),
                        "already_reversed": already,
                        "requested": line["quantity"],
                        "remaining_reversible": available,
                    },
                )
            targets.append((sale_line, line["quantity"]))

        ts = now_iso()
        cur = conn.execute(
            """
            INSERT INTO consignment_corrections (
                correction_no, sale_id, order_no, store_code,
                content_hash, content_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                correction_no,
                sale["id"],
                order_no,
                store_code,
                content_hash,
                canonical,
                ts,
            ),
        )
        correction_id = int(cur.lastrowid)
        for sale_line, qty in targets:
            conn.execute(
                """
                INSERT INTO consignment_correction_lines (
                    correction_id, sale_line_id, issue_id, batch_no,
                    quantity, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    correction_id,
                    sale_line["id"],
                    sale_line["issue_id"],
                    sale_line["batch_no"],
                    qty,
                    ts,
                ),
            )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return get_correction(conn, correction_no), False


def get_correction(conn: sqlite3.Connection, correction_no: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM consignment_corrections WHERE correction_no = ?",
        (correction_no,),
    ).fetchone()
    if row is None:
        raise orders.rules_service.NotFoundError("consignment_correction")
    line_rows = conn.execute(
        """
        SELECT ccl.*, csl.unit_price_cents
        FROM consignment_correction_lines ccl
        JOIN consignment_sale_lines csl ON csl.id = ccl.sale_line_id
        WHERE ccl.correction_id = ?
        ORDER BY ccl.issue_id, ccl.batch_no IS NULL, ccl.batch_no
        """,
        (row["id"],),
    ).fetchall()
    lines = []
    for lr in line_rows:
        lines.append(
            {
                "correction_line_id": lr["id"],
                "sale_line_id": lr["sale_line_id"],
                "issue_id": lr["issue_id"],
                "batch_no": lr["batch_no"],
                "quantity": int(lr["quantity"]),
                "unit_price_cents": int(lr["unit_price_cents"]),
                "amount_cents": -int(lr["quantity"]) * int(lr["unit_price_cents"]),
                "settled": lr["settlement_id"] is not None,
                "settlement_id": lr["settlement_id"],
            }
        )
    return {
        "correction_id": int(row["id"]),
        "correction_no": row["correction_no"],
        "sale_no": conn.execute(
            "SELECT sale_no FROM consignment_sales WHERE id = ?", (row["sale_id"],)
        ).fetchone()["sale_no"],
        "sale_id": int(row["sale_id"]),
        "order_no": row["order_no"],
        "store_code": row["store_code"],
        "lines": lines,
        "total_units": sum(line["quantity"] for line in lines),
        "total_amount_cents": sum(line["amount_cents"] for line in lines),
        "created_at": row["created_at"],
    }


def list_corrections(
    conn: sqlite3.Connection,
    store_code: str | None = None,
    order_no: str | None = None,
    sale_no: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if store_code:
        clauses.append("store_code = ?")
        params.append(store_code)
    if order_no:
        clauses.append("order_no = ?")
        params.append(order_no)
    if sale_no:
        clauses.append(
            "sale_id = (SELECT id FROM consignment_sales WHERE sale_no = ?)"
        )
        params.append(sale_no)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"SELECT correction_no FROM consignment_corrections{where} ORDER BY id",
        params,
    ).fetchall()
    return [get_correction(conn, row["correction_no"]) for row in rows]


# ---------------------------------------------------------------------------
# Consignment returns (寄售退回: unsold + sold in one document)
# ---------------------------------------------------------------------------


def _clean_return_lines(raw_lines: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_lines, list) or not raw_lines:
        raise ConsignmentError(
            422, "invalid_lines", "lines must be a non-empty list"
        )
    cleaned: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_lines):
        if not isinstance(raw, dict):
            raise ConsignmentError(
                422, "invalid_lines", f"line {index} must be an object"
            )
        kind = orders.first_key(raw, "kind", "line_type", "type", "return_kind")
        kind = str(kind or KIND_UNSOLD).strip().lower()
        if kind not in (KIND_UNSOLD, KIND_SOLD):
            raise ConsignmentError(
                422,
                "invalid_return_kind",
                "line kind must be 'unsold' or 'sold'",
                {"line": index, "kind": kind},
            )
        issue_id = orders.clean_issue_id(
            orders.first_key(
                raw, "issue_id", "issueId", "issue", "issue_code", "period"
            )
        )
        batch_no = orders.clean_batch_no(
            orders.first_key(raw, "batch_no", "batchNo", "batch", "print_batch")
        )
        quantity = orders.parse_positive_int(
            orders.first_key(
                raw, "quantity", "qty", "copies", "count", "amount", "units"
            ),
            "quantity",
        )
        cleaned.append(
            {
                "kind": kind,
                "issue_id": issue_id,
                "batch_no": batch_no,
                "quantity": quantity,
                "sale_no": orders.first_key(
                    raw, "sale_no", "saleNo", "sale_id", "saleId", "original_sale_no"
                ),
            }
        )
    return cleaned


def record_consignment_return(
    conn: sqlite3.Connection,
    return_no: str | None,
    waybill_no: str | None = None,
    order_no: str | None = None,
    raw_lines: list[dict[str, Any]] | None = None,
    declared_total: Any = None,
) -> tuple[dict[str, Any], bool]:
    return_no = clean_doc_no(return_no, "return_no")
    lines = _clean_return_lines(raw_lines)
    total_units = sum(line["quantity"] for line in lines)
    if declared_total is not None:
        if orders.parse_positive_int(declared_total, "total_units") != total_units:
            raise ConsignmentError(
                422,
                "return_total_mismatch",
                "total_units must equal the sum of the line quantities",
                {"total_units": total_units},
            )

    conn.execute("BEGIN IMMEDIATE")
    try:
        order, consignment = _require_shipped_consignment(
            conn, waybill_no, order_no
        )
        order_no = order["order_no"]
        waybill_no = order["waybill_no"]
        store_code = consignment["store_code"]

        # Canonical content from request-derived fields only (business
        # numbers, never database ids) so an identical retry hashes the same.
        canonical_lines = sorted(
            [
                (
                    line["kind"],
                    line["issue_id"],
                    line["batch_no"],
                    line["quantity"],
                    str(line["sale_no"]).strip()
                    if line["kind"] == KIND_SOLD and line["sale_no"] is not None
                    else None,
                )
                for line in lines
            ],
            key=lambda item: (item[0], item[1], item[2] or "", item[4] or ""),
        )
        canonical, content_hash = _canonical(
            {
                "order_no": order_no,
                "waybill_no": waybill_no,
                "store_code": store_code,
                "lines": canonical_lines,
            }
        )

        # Idempotency check precedes every capacity check: re-sending the
        # original document after its effects are already booked must replay
        # instead of failing against the now-consumed capacity.
        existing = conn.execute(
            "SELECT * FROM consignment_returns WHERE return_no = ?", (return_no,)
        ).fetchone()
        if existing is not None:
            if existing["content_hash"] != content_hash:
                raise ConsignmentError(
                    409,
                    "consignment_return_content_conflict",
                    "return_no was already submitted with different content",
                    {
                        "return_no": return_no,
                        "original": json.loads(existing["content_json"]),
                    },
                )
            conn.execute("COMMIT")
            return get_consignment_return(conn, return_no), True

        # Whole-document validation first; nothing is posted on any failure.
        prepared: list[dict[str, Any]] = []
        seen_sold: set[tuple[str, str | None, int]] = set()
        seen_unsold: set[tuple[str, str | None]] = set()
        for line in lines:
            key = (line["issue_id"], line["batch_no"])
            shipped = _allocation_quantity(
                conn, order_no, line["issue_id"], line["batch_no"]
            )
            if shipped <= 0:
                raise ConsignmentError(
                    409,
                    "batch_not_on_waybill",
                    "this waybill contains no shipped copies of that "
                    "issue/batch; nothing can be returned against it",
                    {
                        "order_no": order_no,
                        "waybill_no": waybill_no,
                        "issue_id": line["issue_id"],
                        "batch_no": line["batch_no"],
                    },
                )

            item = dict(line)
            if line["kind"] == KIND_SOLD:
                if not line["sale_no"]:
                    raise ConsignmentError(
                        422,
                        "sold_return_requires_sale",
                        "a sold return line must name the original sale_no",
                        {"issue_id": line["issue_id"], "batch_no": line["batch_no"]},
                    )
                sale = conn.execute(
                    "SELECT * FROM consignment_sales WHERE sale_no = ?",
                    (str(line["sale_no"]).strip(),),
                ).fetchone()
                if sale is None:
                    raise orders.rules_service.NotFoundError("consignment_sale")
                if sale["order_no"] != order_no or sale["store_code"] != store_code:
                    raise ConsignmentError(
                        409,
                        "sale_not_for_waybill",
                        "the referenced sale belongs to a different store, "
                        "waybill or order",
                        {
                            "sale_no": sale["sale_no"],
                            "order_no": order_no,
                            "store_code": store_code,
                        },
                    )
                sale_line = conn.execute(
                    "SELECT * FROM consignment_sale_lines "
                    "WHERE sale_id = ? AND issue_id = ? AND batch_no IS ?",
                    (sale["id"], line["issue_id"], line["batch_no"]),
                ).fetchone()
                if sale_line is None:
                    raise ConsignmentError(
                        422,
                        "sale_line_not_found",
                        "the original sale has no matching issue/batch line",
                        {
                            "sale_no": sale["sale_no"],
                            "issue_id": line["issue_id"],
                            "batch_no": line["batch_no"],
                        },
                    )
                already = _sale_line_reversed(conn, sale_line["id"])
                reversible = int(sale_line["quantity"]) - already
                dedup_key = (line["issue_id"], line["batch_no"], sale_line["id"])
                if dedup_key in seen_sold:
                    raise ConsignmentError(
                        422,
                        "duplicate_return_line",
                        "duplicate sold return line; merge the quantities",
                    )
                seen_sold.add(dedup_key)
                if line["quantity"] > reversible:
                    raise ConsignmentError(
                        409,
                        "sold_return_exceeds_sale",
                        "corrections together with sold returns would reverse "
                        "more copies than the original sale line reported",
                        {
                            "sale_no": sale["sale_no"],
                            "issue_id": line["issue_id"],
                            "batch_no": line["batch_no"],
                            "original_quantity": int(sale_line["quantity"]),
                            "already_reversed": already,
                            "requested": line["quantity"],
                            "remaining_reversible": reversible,
                        },
                    )
                item["sale_line_id"] = sale_line["id"]
                item["unit_price_cents"] = int(sale_line["unit_price_cents"])
            else:
                if key in seen_unsold:
                    raise ConsignmentError(
                        422,
                        "duplicate_return_line",
                        "duplicate unsold return line; merge the quantities",
                    )
                seen_unsold.add(key)
            prepared.append(item)

        # Global waybill invariant: net_sold + recovered <= shipped.
        # A sold return moves one unit from net_sold to recovered, so their
        # sum is unchanged and it needs no physical slack; only unsold
        # returns consume reportable copies.  Sold lines are additionally
        # capped per original sale line above (corrections + sold returns
        # together never reverse more than that line reported).
        unsold_by_key: dict[tuple[str, str | None], int] = {}
        for line in prepared:
            if line["kind"] == KIND_UNSOLD:
                key = (line["issue_id"], line["batch_no"])
                unsold_by_key[key] = unsold_by_key.get(key, 0) + line["quantity"]
        for (issue_id, batch_no), qty in unsold_by_key.items():
            counters = waybill_counters(conn, order_no, issue_id, batch_no)
            if qty > counters["reportable"]:
                raise ConsignmentError(
                    409,
                    "return_exceeds_shipped",
                    "net sold plus physically recovered copies would exceed "
                    "the quantity shipped on this waybill/issue/batch",
                    {
                        "order_no": order_no,
                        "waybill_no": waybill_no,
                        "issue_id": issue_id,
                        "batch_no": batch_no,
                        "unsold_requested": qty,
                        **counters,
                    },
                )

        ts = now_iso()
        cur = conn.execute(
            """
            INSERT INTO consignment_returns (
                return_no, order_no, waybill_no, store_code, total_units,
                content_hash, content_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                return_no,
                order_no,
                waybill_no,
                store_code,
                total_units,
                content_hash,
                canonical,
                ts,
            ),
        )
        return_id = int(cur.lastrowid)
        for line in prepared:
            conn.execute(
                """
                INSERT INTO consignment_return_lines (
                    return_id, kind, issue_id, batch_no, quantity,
                    sale_line_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    return_id,
                    line["kind"],
                    line["issue_id"],
                    line["batch_no"],
                    line["quantity"],
                    line.get("sale_line_id"),
                    ts,
                ),
            )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return get_consignment_return(conn, return_no), False


def get_consignment_return(conn: sqlite3.Connection, return_no: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM consignment_returns WHERE return_no = ?", (return_no,)
    ).fetchone()
    if row is None:
        raise orders.rules_service.NotFoundError("consignment_return")
    line_rows = conn.execute(
        """
        SELECT crl.*, csl.unit_price_cents AS sale_price
        FROM consignment_return_lines crl
        LEFT JOIN consignment_sale_lines csl ON csl.id = crl.sale_line_id
        WHERE crl.return_id = ?
        ORDER BY crl.kind, crl.issue_id, crl.batch_no IS NULL, crl.batch_no
        """,
        (row["id"],),
    ).fetchall()
    lines = []
    for lr in line_rows:
        price = int(lr["sale_price"]) if lr["sale_price"] is not None else None
        amount = (
            -int(lr["quantity"]) * price
            if lr["kind"] == KIND_SOLD and price is not None
            else 0
        )
        lines.append(
            {
                "return_line_id": lr["id"],
                "kind": lr["kind"],
                "issue_id": lr["issue_id"],
                "batch_no": lr["batch_no"],
                "quantity": int(lr["quantity"]),
                "sale_line_id": lr["sale_line_id"],
                "unit_price_cents": price,
                "amount_cents": amount,
                "settled": lr["settlement_id"] is not None,
                "settlement_id": lr["settlement_id"],
            }
        )
    unsold = sum(line["quantity"] for line in lines if line["kind"] == KIND_UNSOLD)
    sold = sum(line["quantity"] for line in lines if line["kind"] == KIND_SOLD)
    return {
        "return_id": int(row["id"]),
        "return_no": row["return_no"],
        "order_no": row["order_no"],
        "waybill_no": row["waybill_no"],
        "store_code": row["store_code"],
        "lines": lines,
        "total_units": int(row["total_units"]),
        "unsold_units": unsold,
        "sold_units": sold,
        "total_amount_cents": sum(line["amount_cents"] for line in lines),
        "created_at": row["created_at"],
    }


def list_consignment_returns(
    conn: sqlite3.Connection,
    store_code: str | None = None,
    order_no: str | None = None,
    waybill_no: str | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if store_code:
        clauses.append("store_code = ?")
        params.append(store_code)
    if order_no:
        clauses.append("order_no = ?")
        params.append(order_no)
    if waybill_no:
        clauses.append("waybill_no = ?")
        params.append(waybill_no)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"SELECT return_no FROM consignment_returns{where} ORDER BY id", params
    ).fetchall()
    return [get_consignment_return(conn, row["return_no"]) for row in rows]


# ---------------------------------------------------------------------------
# Settlement bills (结算单)
# ---------------------------------------------------------------------------


def _pending_sale_lines(conn: sqlite3.Connection, store_code: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT csl.*, cs.sale_no, cs.order_no, cs.waybill_no
        FROM consignment_sale_lines csl
        JOIN consignment_sales cs ON cs.id = csl.sale_id
        WHERE cs.store_code = ? AND csl.settlement_id IS NULL
        ORDER BY csl.id
        """,
        (store_code,),
    ).fetchall()
    return [dict(row) for row in rows]


def _pending_correction_lines(
    conn: sqlite3.Connection, store_code: str
) -> list[dict[str, Any]]:
    # The corrections table carries no waybill column; join via the sale.
    rows = conn.execute(
        """
        SELECT ccl.*, cc.correction_no, cc.order_no, cs.waybill_no
        FROM consignment_correction_lines ccl
        JOIN consignment_corrections cc ON cc.id = ccl.correction_id
        JOIN consignment_sales cs ON cs.id = cc.sale_id
        WHERE cc.store_code = ? AND ccl.settlement_id IS NULL
        ORDER BY ccl.id
        """,
        (store_code,),
    ).fetchall()
    return [dict(row) for row in rows]


def _pending_sold_return_lines(
    conn: sqlite3.Connection, store_code: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT crl.*, cr.return_no, cr.order_no, cr.waybill_no
        FROM consignment_return_lines crl
        JOIN consignment_returns cr ON cr.id = crl.return_id
        WHERE cr.store_code = ? AND crl.kind = 'sold'
          AND crl.settlement_id IS NULL
        ORDER BY crl.id
        """,
        (store_code,),
    ).fetchall()
    return [dict(row) for row in rows]


def _settlement_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    entry_rows = conn.execute(
        "SELECT * FROM consignment_settlement_entries WHERE settlement_id = ? "
        "ORDER BY id",
        (row["id"],),
    ).fetchall()
    entries = [
        {
            "entry_id": int(er["id"]),
            "source_type": er["source_type"],
            "source_doc_id": int(er["source_doc_id"]),
            "source_doc_no": er["source_doc_no"],
            "source_line_id": int(er["source_line_id"]),
            "order_no": er["order_no"],
            "waybill_no": er["waybill_no"],
            "issue_id": er["issue_id"],
            "batch_no": er["batch_no"],
            "quantity": int(er["quantity"]),
            "unit_price_cents": int(er["unit_price_cents"]),
            "amount_cents": int(er["amount_cents"]),
        }
        for er in entry_rows
    ]
    return {
        "settlement_id": int(row["id"]),
        "settlement_no": row["settlement_no"],
        "store_code": row["store_code"],
        "entries": entries,
        "items": entries,
        "entry_count": len(entries),
        "total_amount_cents": int(row["total_amount_cents"]),
        "total": int(row["total_amount_cents"]),
        "created_at": row["created_at"],
        "content": json.loads(row["content_json"]),
    }


def create_settlement(
    conn: sqlite3.Connection, settlement_no: str | None, store_code: str | None
) -> tuple[dict[str, Any], bool, bool]:
    """Settle every currently-unsettled money line of one store.

    Returns ``(bill, replayed, created)`` where exactly one of ``replayed``
    / ``created`` is True when a bill row exists:

    * new bill:        ``replayed=False, created=True``
    * identical retry: ``replayed=True,  created=False`` (original bill)
    * no pending items: both False, no row is written and the settlement
      number stays free for a later attempt.

    Same number + a different store always conflicts.
    """
    settlement_no = clean_doc_no(settlement_no, "settlement_no")
    store_code = clean_store_code(store_code)
    try:
        return _create_settlement_tx(conn, settlement_no, store_code)
    except sqlite3.IntegrityError:
        # A concurrent transaction committed the same settlement_no first.
        # BEGIN IMMEDIATE serializes writers, so the winner is now visible;
        # replay its bill (or conflict on a different store).
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        return _create_settlement_tx(conn, settlement_no, store_code)


def _create_settlement_tx(
    conn: sqlite3.Connection, settlement_no: str, store_code: str
) -> tuple[dict[str, Any], bool, bool]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute(
            "SELECT * FROM consignment_settlements WHERE settlement_no = ?",
            (settlement_no,),
        ).fetchone()
        if existing is not None:
            if existing["store_code"] != store_code:
                raise ConsignmentError(
                    409,
                    "settlement_store_conflict",
                    "settlement_no was already used for a different store",
                    {
                        "settlement_no": settlement_no,
                        "requested_store": store_code,
                        "original_store": existing["store_code"],
                    },
                )
            conn.execute("COMMIT")
            return _settlement_dict(conn, existing), True, False

        sale_lines = _pending_sale_lines(conn, store_code)
        correction_lines = _pending_correction_lines(conn, store_code)
        sold_return_lines = _pending_sold_return_lines(conn, store_code)
        if not sale_lines and not correction_lines and not sold_return_lines:
            conn.execute("COMMIT")
            return (
                {
                    "settlement_no": settlement_no,
                    "store_code": store_code,
                    "entries": [],
                    "items": [],
                    "entry_count": 0,
                    "total_amount_cents": 0,
                    "total": 0,
                    "created": False,
                    "message": "no_pending_items",
                },
                False,
                False,
            )

        ts = now_iso()
        cur = conn.execute(
            """
            INSERT INTO consignment_settlements (
                settlement_no, store_code, total_amount_cents,
                content_json, created_at
            ) VALUES (?, ?, 0, ?, ?)
            """,
            (settlement_no, store_code, "{}", ts),
        )
        settlement_id = int(cur.lastrowid)

        entries: list[dict[str, Any]] = []

        def add_entry(
            source_type: str,
            doc_id: int,
            doc_no: str,
            line_id: int,
            order_no: str,
            waybill_no: str,
            issue_id: str,
            batch_no: str | None,
            quantity: int,
            unit_price: int,
            sign: int,
        ) -> None:
            amount = sign * quantity * unit_price
            conn.execute(
                """
                INSERT INTO consignment_settlement_entries (
                    settlement_id, source_type, source_doc_id, source_doc_no,
                    source_line_id, order_no, waybill_no, issue_id, batch_no,
                    quantity, unit_price_cents, amount_cents, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    settlement_id,
                    source_type,
                    doc_id,
                    doc_no,
                    line_id,
                    order_no,
                    waybill_no,
                    issue_id,
                    batch_no,
                    quantity,
                    unit_price,
                    amount,
                    ts,
                ),
            )
            entries.append(
                {
                    "source_type": source_type,
                    "source_doc_no": doc_no,
                    "order_no": order_no,
                    "waybill_no": waybill_no,
                    "issue_id": issue_id,
                    "batch_no": batch_no,
                    "quantity": quantity,
                    "unit_price_cents": unit_price,
                    "amount_cents": amount,
                }
            )

        for row in sale_lines:
            add_entry(
                SOURCE_SALE,
                int(row["sale_id"]),
                row["sale_no"],
                int(row["id"]),
                row["order_no"],
                row["waybill_no"],
                row["issue_id"],
                row["batch_no"],
                int(row["quantity"]),
                int(row["unit_price_cents"]),
                1,
            )
            conn.execute(
                "UPDATE consignment_sale_lines SET settlement_id = ? WHERE id = ?",
                (settlement_id, row["id"]),
            )
        for row in correction_lines:
            add_entry(
                SOURCE_CORRECTION,
                int(row["correction_id"]),
                row["correction_no"],
                int(row["id"]),
                row["order_no"],
                row["waybill_no"],
                row["issue_id"],
                row["batch_no"],
                int(row["quantity"]),
                # The price is not stored on correction lines; the original
                # sale line's fixed price governs the reversal.
                int(
                    conn.execute(
                        "SELECT unit_price_cents FROM consignment_sale_lines "
                        "WHERE id = ?",
                        (row["sale_line_id"],),
                    ).fetchone()["unit_price_cents"]
                ),
                -1,
            )
            conn.execute(
                "UPDATE consignment_correction_lines SET settlement_id = ? "
                "WHERE id = ?",
                (settlement_id, row["id"]),
            )
        for row in sold_return_lines:
            price = int(
                conn.execute(
                    "SELECT unit_price_cents FROM consignment_sale_lines "
                    "WHERE id = ?",
                    (row["sale_line_id"],),
                ).fetchone()["unit_price_cents"]
            )
            add_entry(
                SOURCE_SOLD_RETURN,
                int(row["return_id"]),
                row["return_no"],
                int(row["id"]),
                row["order_no"],
                row["waybill_no"],
                row["issue_id"],
                row["batch_no"],
                int(row["quantity"]),
                price,
                -1,
            )
            conn.execute(
                "UPDATE consignment_return_lines SET settlement_id = ? WHERE id = ?",
                (settlement_id, row["id"]),
            )

        total = sum(entry["amount_cents"] for entry in entries)
        content, _ = _canonical(
            {
                "settlement_no": settlement_no,
                "store_code": store_code,
                "entries": sorted(
                    [
                        (
                            entry["source_type"],
                            entry["source_doc_no"],
                            entry["order_no"],
                            entry["waybill_no"],
                            entry["issue_id"],
                            entry["batch_no"],
                            entry["quantity"],
                            entry["unit_price_cents"],
                            entry["amount_cents"],
                        )
                        for entry in entries
                    ],
                    key=lambda item: (item[0], item[1], item[4], item[5] or ""),
                ),
            }
        )
        conn.execute(
            "UPDATE consignment_settlements SET total_amount_cents = ?, "
            "content_json = ? WHERE id = ?",
            (total, content, settlement_id),
        )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    row = conn.execute(
        "SELECT * FROM consignment_settlements WHERE settlement_no = ?",
        (settlement_no,),
    ).fetchone()
    return _settlement_dict(conn, row), False, True


def get_settlement(conn: sqlite3.Connection, settlement_no: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM consignment_settlements WHERE settlement_no = ?",
        (settlement_no,),
    ).fetchone()
    if row is None:
        raise orders.rules_service.NotFoundError("consignment_settlement")
    return _settlement_dict(conn, row)


def list_settlements(
    conn: sqlite3.Connection, store_code: str | None = None
) -> list[dict[str, Any]]:
    if store_code:
        rows = conn.execute(
            "SELECT * FROM consignment_settlements WHERE store_code = ? ORDER BY id",
            (store_code,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM consignment_settlements ORDER BY id"
        ).fetchall()
    return [_settlement_dict(conn, row) for row in rows]


def pending_summary(conn: sqlite3.Connection, store_code: str) -> dict[str, Any]:
    """Preview of what the next settlement bill for a store would contain."""
    store_code = clean_store_code(store_code)
    sale_lines = _pending_sale_lines(conn, store_code)
    correction_lines = _pending_correction_lines(conn, store_code)
    sold_return_lines = _pending_sold_return_lines(conn, store_code)
    total = 0
    for row in sale_lines:
        total += int(row["quantity"]) * int(row["unit_price_cents"])
    for row in correction_lines:
        price = conn.execute(
            "SELECT unit_price_cents FROM consignment_sale_lines WHERE id = ?",
            (row["sale_line_id"],),
        ).fetchone()["unit_price_cents"]
        total -= int(row["quantity"]) * int(price)
    for row in sold_return_lines:
        price = conn.execute(
            "SELECT unit_price_cents FROM consignment_sale_lines WHERE id = ?",
            (row["sale_line_id"],),
        ).fetchone()["unit_price_cents"]
        total -= int(row["quantity"]) * int(price)
    return {
        "store_code": store_code,
        "pending_sale_lines": len(sale_lines),
        "pending_correction_lines": len(correction_lines),
        "pending_sold_return_lines": len(sold_return_lines),
        "pending_total_amount_cents": total,
        "has_pending_items": bool(
            sale_lines or correction_lines or sold_return_lines
        ),
    }


# ---------------------------------------------------------------------------
# Waybill read model
# ---------------------------------------------------------------------------


def waybill_status(
    conn: sqlite3.Connection,
    waybill_no: str | None = None,
    order_no: str | None = None,
) -> dict[str, Any]:
    """Per issue/batch net sold, recovered and still-reportable copies."""
    order_no_resolved, waybill_no_resolved = _resolve_waybill(
        conn, waybill_no, order_no
    )
    order, consignment = _consignment_order_row(conn, order_no_resolved)
    alloc_rows = conn.execute(
        "SELECT issue_id, batch_no, quantity, returned_units "
        "FROM shipment_allocations WHERE order_no = ? "
        "ORDER BY issue_id, batch_no IS NULL, batch_no",
        (order_no_resolved,),
    ).fetchall()
    items = []
    totals = {"shipped": 0, "net_sold": 0, "recovered": 0, "reportable": 0}
    for alloc in alloc_rows:
        counters = waybill_counters(
            conn, order_no_resolved, alloc["issue_id"], alloc["batch_no"]
        )
        item = {
            "issue_id": alloc["issue_id"],
            "batch_no": alloc["batch_no"],
            **counters,
        }
        items.append(item)
        for key in totals:
            totals[key] += counters[key]
    return {
        "order_no": order_no_resolved,
        "waybill_no": waybill_no_resolved or None,
        "store_code": consignment["store_code"],
        "status": order["status"],
        "shipped": order["status"] == orders.STATUS_SHIPPED,
        "items": items,
        "lines": items,
        "totals": totals,
    }
