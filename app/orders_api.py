"""HTTP API for replenishment orders, issue inventory and recovery.

The primary vocabulary is ``/api/orders`` + ``/api/issues``.  Common
alternative prefixes/spellings are exposed as aliases so existing store or
warehouse clients can integrate naturally; the original rule endpoints in
``app.main`` are untouched.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Response

from . import orders_service as svc
from .database import connect

router = APIRouter(tags=["orders"])


def get_db() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


DbConn = Annotated[sqlite3.Connection, Depends(get_db)]


def order_envelope(rep: dict[str, Any]) -> dict[str, Any]:
    # Top-level fields plus common nested envelopes; no reference cycle
    # because the wrapper itself is new and is never referenced from rep.
    return {**rep, "order": rep, "data": rep}


def issue_envelope(rep: dict[str, Any]) -> dict[str, Any]:
    return {**rep, "issue": rep, "data": rep}


def recall_envelope(rep: dict[str, Any]) -> dict[str, Any]:
    return {**rep, "recall": rep, "data": rep}


def return_envelope(rep: dict[str, Any]) -> dict[str, Any]:
    return {**rep, "return": rep, "data": rep}


def normalize_order_payload(
    body: dict[str, Any], path_order_no: str | None = None
) -> tuple[str, str, list[dict[str, Any]], dict[str, Any] | None]:
    if not isinstance(body, dict):
        raise svc.OrderError(422, "invalid_body", "JSON object required")
    order_no = svc.first_key(
        body, "order_no", "orderNo", "order_id", "orderId", "id", "po_no", "poNumber"
    )
    if path_order_no is not None:
        if order_no is not None and str(order_no) != path_order_no:
            raise svc.OrderError(
                422,
                "order_no_mismatch",
                "order_no in path and body must match",
            )
        order_no = path_order_no
    region = svc.first_key(
        body,
        "region_code",
        "regionCode",
        "region",
        "receiving_region",
        "delivery_region",
        "shipping_region",
        "ship_to_region",
    )
    lines = svc.first_key(
        body, "lines", "items", "entries", "order_lines", "orderLines", "publications"
    )
    # Consignment block is validated after issue ids are normalized inside
    # the service layer; absence means an ordinary order.
    consignment_payload = _extract_consignment_payload(body, lines or [])
    return (
        svc.clean_order_no(order_no),
        str(region) if region else "",
        lines,
        consignment_payload,
    )


def _extract_consignment_payload(
    body: dict[str, Any], raw_lines: list[dict[str, Any]]
) -> dict[str, Any] | None:
    from . import consignment_service as consign

    normalized = svc.normalize_lines(raw_lines)
    # Per-line prices live on the raw line objects; normalize_lines keeps
    # only issue_id/quantity, so lift them onto the normalized lines first.
    for normalized_line, raw_line in zip(normalized, raw_lines):
        if isinstance(raw_line, dict):
            price = svc.first_key(
                raw_line,
                "unit_price_cents",
                "unitPriceCents",
                "unit_price",
                "unitPrice",
                "consignment_price_cents",
                "price_cents",
                "price",
            )
            if price is not None:
                normalized_line["unit_price_cents"] = price
    store_code, prices = consign.extract_consignment(body, normalized)
    if store_code is None:
        return None
    return {"store_code": store_code, "prices": prices}


# ---------------------------------------------------------------------------
# Issues / inventory
# ---------------------------------------------------------------------------


@router.post("/api/issues", status_code=201)
@router.post("/api/warehouse/issues", status_code=201)
def create_issue(
    body: dict[str, Any], response: Response, db: DbConn
) -> dict[str, Any]:
    issue_id = svc.first_key(body, "issue_id", "issueId", "id", "code", "issue_code")
    publication_id = svc.first_key(
        body, "publication_id", "publicationId", "publication", "pub_id"
    )
    label = svc.first_key(body, "label", "name", "issue_label", "title")
    rep = svc.create_issue(db, str(issue_id), str(publication_id), label)
    response.status_code = 201
    return issue_envelope(rep)


@router.get("/api/issues")
@router.get("/api/warehouse/issues")
@router.get("/api/warehouse/inventory")
@router.get("/api/inventory")
@router.get("/api/stock")
def list_issues(
    db: DbConn,
    publication_id: str | None = Query(default=None),
    publication: str | None = Query(default=None),
) -> dict[str, Any]:
    issues = svc.list_issues(db)
    pub = publication_id or publication
    if pub:
        issues = [i for i in issues if i["publication_id"] == pub]
    return {
        "issues": issues,
        "items": issues,
        "inventory": issues,
        "data": issues,
        "count": len(issues),
    }


@router.get("/api/publications/{publication_id}/issues")
def list_publication_issues(publication_id: str, db: DbConn) -> dict[str, Any]:
    issues = [i for i in svc.list_issues(db) if i["publication_id"] == publication_id]
    return {
        "publication_id": publication_id,
        "issues": issues,
        "items": issues,
        "count": len(issues),
    }


@router.get("/api/issues/{issue_id}")
@router.get("/api/warehouse/issues/{issue_id}")
@router.get("/api/inventory/{issue_id}")
@router.get("/api/warehouse/inventory/{issue_id}")
@router.get("/api/warehouse/stock/{issue_id}")
def get_issue(issue_id: str, db: DbConn) -> dict[str, Any]:
    return issue_envelope(svc.issue_representation(db, issue_id))


@router.get("/api/issues/{issue_id}/availability")
@router.get("/api/warehouse/issues/{issue_id}/availability")
def get_availability(
    issue_id: str,
    db: DbConn,
    region: str | None = Query(default=None),
    region_code: str | None = Query(default=None),
) -> dict[str, Any]:
    rep = svc.issue_representation(db, issue_id)
    code = region or region_code
    if code:
        code = code.strip().upper()
    allowed: bool | None = None
    if code:
        allowed = svc.effective_allowed(db, rep["publication_id"], code)
    payload = {
        "issue_id": issue_id,
        "available": rep["available"],
        "available_units": rep["available_units"],
        "reserved": rep["reserved"],
        "reserved_units": rep["reserved_units"],
        "shipped": rep["shipped"],
        "shipped_units": rep["shipped_units"],
        "quarantined": rep["quarantined"],
        "quarantined_units": rep["quarantined_units"],
        "uncovered_reserved_units": rep["uncovered_reserved_units"],
        "total": rep["total"],
        "region_code": code,
        "distribution_allowed": allowed,
        # Recalled copies are already excluded from `available`, so a
        # quarantined batch can never be ordered by anyone.
        "can_order": (True if allowed is None else bool(allowed))
        and rep["available"] > 0,
        "orderable_quantity": rep["available"]
        if allowed is None or allowed
        else 0,
    }
    return {**payload, "data": payload}


@router.post("/api/issues/{issue_id}/stock-in")
@router.post("/api/issues/{issue_id}/stock")
@router.post("/api/issues/{issue_id}/replenish")
@router.post("/api/issues/{issue_id}/restock")
@router.post("/api/warehouse/issues/{issue_id}/stock-in")
@router.post("/api/warehouse/issues/{issue_id}/stock")
@router.post("/api/warehouse/issues/{issue_id}/restock")
@router.post("/api/warehouse/inventory/{issue_id}/stock-in")
@router.post("/api/inventory/{issue_id}/stock-in")
@router.post("/api/inventory/{issue_id}/replenish")
def stock_in_issue(
    issue_id: str,
    db: DbConn,
    body: dict[str, Any] | None = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    payload = body or {}
    amount = svc.first_key(
        payload, "amount", "quantity", "qty", "units", "delta", "copies", "count"
    )
    key = idempotency_key or svc.first_key(
        payload, "idempotency_key", "idempotencyKey", "request_id"
    )
    note = svc.first_key(payload, "note", "reason", "memo")
    publication_id = svc.first_key(
        payload, "publication_id", "publicationId", "publication", "pub_id"
    )
    label = svc.first_key(payload, "label", "name", "issue_label", "issue_number")
    batch_no = svc.first_key(payload, "batch_no", "batchNo", "batch", "print_batch")
    rep, replayed = svc.stock_in(
        db, issue_id, amount, key, note, publication_id, label, batch_no
    )
    return {**issue_envelope(rep), "replayed": replayed}


@router.get("/api/warehouse/movements")
@router.get("/api/stock/movements")
def list_movements(db: DbConn, limit: int = Query(default=200, le=1000)) -> dict[str, Any]:
    movements = svc.list_movements(db, limit=limit)
    return {"movements": movements, "items": movements, "count": len(movements)}


@router.get("/api/issues/{issue_id}/batches")
@router.get("/api/warehouse/issues/{issue_id}/batches")
def list_issue_batches(issue_id: str, db: DbConn) -> dict[str, Any]:
    return svc.list_batches(db, issue_id)


# ---------------------------------------------------------------------------
# Print-batch recalls
# ---------------------------------------------------------------------------


@router.post("/api/recalls", status_code=201)
@router.post("/api/warehouse/recalls", status_code=201)
def create_recall(
    body: dict[str, Any], response: Response, db: DbConn
) -> dict[str, Any]:
    issue_id = svc.first_key(body, "issue_id", "issueId", "issue", "issue_code")
    batch_no = svc.first_key(body, "batch_no", "batchNo", "batch", "print_batch")
    reason = svc.first_key(body, "reason", "note", "memo")
    if issue_id is None:
        raise svc.OrderError(422, "invalid_issue_id", "issue_id is required")
    rep, created = svc.create_recall(db, str(issue_id), batch_no, reason)
    # Repeating the same recall returns the same recall (200, not a new row).
    response.status_code = 201 if created else 200
    response.headers["X-Recall-Created"] = "true" if created else "false"
    response.headers["X-Idempotent-Replay"] = "false" if created else "true"
    return recall_envelope(rep)


@router.get("/api/recalls")
@router.get("/api/warehouse/recalls")
def list_recalls(
    db: DbConn,
    issue_id: str | None = Query(default=None),
    batch_no: str | None = Query(default=None),
) -> dict[str, Any]:
    recalls = svc.list_recalls(db, issue_id=issue_id, batch_no=batch_no)
    return {"recalls": recalls, "items": recalls, "count": len(recalls)}


@router.get("/api/recalls/{recall_id}")
@router.get("/api/warehouse/recalls/{recall_id}")
def get_recall(recall_id: int, db: DbConn) -> dict[str, Any]:
    return recall_envelope(svc.get_recall(db, recall_id))


@router.post("/api/issues/{issue_id}/recalls", status_code=201)
@router.post("/api/warehouse/issues/{issue_id}/recalls", status_code=201)
def create_issue_recall(
    issue_id: str,
    body: dict[str, Any],
    response: Response,
    db: DbConn,
) -> dict[str, Any]:
    batch_no = svc.first_key(body, "batch_no", "batchNo", "batch", "print_batch")
    reason = svc.first_key(body, "reason", "note", "memo")
    rep, created = svc.create_recall(db, issue_id, batch_no, reason)
    response.status_code = 201 if created else 200
    response.headers["X-Recall-Created"] = "true" if created else "false"
    return recall_envelope(rep)


# ---------------------------------------------------------------------------
# Warehouse returns (退回单) against a recall + waybill
# ---------------------------------------------------------------------------


@router.post("/api/returns", status_code=201)
@router.post("/api/warehouse/returns", status_code=201)
def record_return(
    body: dict[str, Any], response: Response, db: DbConn
) -> dict[str, Any]:
    return_no = svc.first_key(
        body, "return_no", "returnNo", "return_id", "id", "receipt_no"
    )
    recall_id = svc.first_key(body, "recall_id", "recallId", "recall")
    waybill_no = svc.first_key(
        body, "waybill_no", "waybill", "tracking_no", "tracking_number"
    )
    order_no = svc.first_key(body, "order_no", "orderNo", "order_id", "orderId")
    lines = svc.first_key(body, "lines", "items", "entries")
    quantity = svc.first_key(body, "quantity", "qty", "copies", "count", "amount", "units")
    if recall_id is None:
        raise svc.OrderError(422, "invalid_recall_id", "recall_id is required")
    try:
        recall_id_value = int(recall_id)
    except (TypeError, ValueError):
        raise svc.OrderError(422, "invalid_recall_id", "recall_id must be an integer")
    rep, replayed = svc.record_return(
        db,
        return_no,
        recall_id_value,
        waybill_no=str(waybill_no) if waybill_no is not None else None,
        order_no=str(order_no) if order_no is not None else None,
        raw_lines=lines,
        quantity=quantity,
    )
    response.status_code = 200 if replayed else 201
    response.headers["X-Idempotent-Replay"] = "true" if replayed else "false"
    return {**return_envelope(rep), "replayed": replayed}


@router.get("/api/returns")
@router.get("/api/warehouse/returns")
def list_returns(
    db: DbConn,
    recall_id: int | None = Query(default=None),
    order_no: str | None = Query(default=None),
) -> dict[str, Any]:
    returns = svc.list_returns(db, recall_id=recall_id, order_no=order_no)
    return {"returns": returns, "items": returns, "count": len(returns)}


@router.post("/api/warehouse/stock-in")
@router.post("/api/warehouse/stock")
@router.post("/api/warehouse/restock")
@router.post("/api/inventory/stock-in")
@router.post("/api/inventory/restock")
@router.post("/api/stock-in")
def stock_in_with_issue_in_body(
    body: dict[str, Any],
    db: DbConn,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    issue_id = svc.first_key(
        body, "issue_id", "issueId", "issue", "code", "id", "sku"
    )
    if issue_id is None:
        raise svc.OrderError(422, "invalid_issue_id", "issue_id is required")
    amount = svc.first_key(
        body, "amount", "quantity", "qty", "units", "delta", "copies", "count"
    )
    key = idempotency_key or svc.first_key(
        body, "idempotency_key", "idempotencyKey", "request_id"
    )
    note = svc.first_key(body, "note", "reason", "memo")
    publication_id = svc.first_key(
        body, "publication_id", "publicationId", "publication", "pub_id"
    )
    label = svc.first_key(body, "label", "name", "issue_label", "issue_number")
    batch_no = svc.first_key(body, "batch_no", "batchNo", "batch", "print_batch")
    rep, replayed = svc.stock_in(
        db, str(issue_id), amount, key, note, publication_id, label, batch_no
    )
    return {**issue_envelope(rep), "replayed": replayed}


# ---------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------


@router.post("/api/orders")
@router.post("/api/replenishment-orders")
@router.post("/api/replenishments")
@router.post("/api/purchase-orders")
@router.post("/api/store/orders")
@router.post("/api/store/replenishment-orders")
@router.post("/api/warehouse/orders")
@router.post("/api/warehouse/replenishment-orders")
def create_order(
    body: dict[str, Any],
    response: Response,
    db: DbConn,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> dict[str, Any]:
    order_no, region, lines, consignment = normalize_order_payload(body)
    if not order_no and idempotency_key:
        order_no = svc.clean_order_no(idempotency_key)
    rep, created = svc.create_order(
        db, order_no, region, lines, consignment=consignment
    )
    response.status_code = 201 if created else 200
    # Metadata goes in headers so a replay body is exactly the original order.
    response.headers["X-Order-Created"] = "true" if created else "false"
    response.headers["X-Idempotent-Replay"] = "false" if created else "true"
    return order_envelope(rep)


@router.put("/api/orders/{order_no}")
@router.put("/api/replenishment-orders/{order_no}")
def put_order(
    order_no: str, body: dict[str, Any], response: Response, db: DbConn
) -> dict[str, Any]:
    order_no2, region, lines, consignment = normalize_order_payload(body, order_no)
    rep, created = svc.create_order(
        db, order_no2, region, lines, consignment=consignment
    )
    response.status_code = 201 if created else 200
    response.headers["X-Order-Created"] = "true" if created else "false"
    response.headers["X-Idempotent-Replay"] = "false" if created else "true"
    return order_envelope(rep)


@router.get("/api/orders")
@router.get("/api/replenishment-orders")
@router.get("/api/store/orders")
@router.get("/api/warehouse/orders")
@router.get("/api/warehouse/replenishment-orders")
def list_orders(
    db: DbConn,
    status: str | None = Query(default=None),
    state: str | None = Query(default=None),
    region: str | None = Query(default=None),
    region_code: str | None = Query(default=None),
) -> dict[str, Any]:
    reps = svc.list_orders(
        db,
        status=status or state,
        region=region or region_code,
    )
    return {
        "orders": reps,
        "items": reps,
        "data": reps,
        "count": len(reps),
        "total": len(reps),
    }


@router.get("/api/orders/{order_no}")
@router.get("/api/replenishment-orders/{order_no}")
@router.get("/api/store/orders/{order_no}")
@router.get("/api/warehouse/orders/{order_no}")
def get_order(order_no: str, db: DbConn) -> dict[str, Any]:
    return order_envelope(svc.get_order(db, order_no))


@router.post("/api/orders/{order_no}/ship")
@router.post("/api/orders/{order_no}/dispatch")
@router.post("/api/orders/{order_no}/deliver")
@router.post("/api/replenishment-orders/{order_no}/ship")
@router.post("/api/store/orders/{order_no}/ship")
@router.post("/api/warehouse/orders/{order_no}/ship")
@router.put("/api/orders/{order_no}/ship")
def ship_order(
    order_no: str, response: Response, db: DbConn
) -> dict[str, Any]:
    rep = svc.request_shipment(db, order_no)
    # accepted == carrier outcome still uncertain: 202 + keep reservation.
    response.status_code = 202 if rep["status"] == svc.STATUS_ACCEPTED else 200
    return {
        **order_envelope(rep),
        "carrier_pending": rep["status"] == svc.STATUS_ACCEPTED,
    }


@router.post("/api/orders/{order_no}/cancel")
@router.post("/api/orders/{order_no}/cancellation")
@router.post("/api/replenishment-orders/{order_no}/cancel")
@router.post("/api/store/orders/{order_no}/cancel")
@router.post("/api/warehouse/orders/{order_no}/cancel")
@router.put("/api/orders/{order_no}/cancel")
def cancel_order(
    order_no: str, response: Response, db: DbConn
) -> dict[str, Any]:
    rep = svc.request_cancellation(db, order_no)
    response.status_code = 202 if rep["status"] == svc.STATUS_ACCEPTED else 200
    return {
        **order_envelope(rep),
        "carrier_pending": rep["status"] == svc.STATUS_ACCEPTED,
    }


@router.post("/api/orders/{order_no}/recover")
@router.post("/api/orders/{order_no}/reconcile")
@router.post("/api/orders/{order_no}/recovery")
@router.post("/api/replenishment-orders/{order_no}/recover")
@router.post("/api/warehouse/orders/{order_no}/recover")
def recover_order(order_no: str, db: DbConn) -> dict[str, Any]:
    result = svc.recover_one(db, order_no)
    rep = svc.get_order(db, order_no)
    return {"recovery": result, **order_envelope(rep)}


@router.post("/api/admin/recover")
@router.post("/api/admin/recovery")
@router.post("/api/admin/recovery/run")
@router.post("/api/recover")
@router.post("/api/recovery")
@router.post("/api/orders/recover")
def recover_all(db: DbConn) -> dict[str, Any]:
    return svc.recover_due_orders(db)
