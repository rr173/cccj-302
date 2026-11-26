"""HTTP API for the consignment (寄售) flow.

Endpoints cover the full chain on top of the existing order/shipment
machinery:

* sales reports (实销单) against a confirmed-shipped consignment waybill
* partial corrections (实销更正) against an original sale
* consignment returns (寄售退回) mixing unsold and sold copies
* store settlement bills (结算单) over all currently-unsettled money lines
* per-waybill net-sold / recovered / reportable quantity read model

Every document number is caller-supplied and idempotent: identical retries
replay the stored document, different content for the same number conflicts.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response

from . import consignment_service as svc
from .database import connect

router = APIRouter(tags=["consignment"])


def get_db() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


DbConn = Annotated[sqlite3.Connection, Depends(get_db)]


def _envelope(rep: dict[str, Any], key: str) -> dict[str, Any]:
    return {**rep, key: rep, "data": rep}


def _sale_ref(body: dict[str, Any]) -> tuple[str | None, str | None, list | None]:
    waybill_no = svc.orders.first_key(
        body, "waybill_no", "waybill", "tracking_no", "tracking_number"
    )
    order_no = svc.orders.first_key(
        body, "order_no", "orderNo", "order_id", "orderId"
    )
    lines = svc.orders.first_key(
        body, "lines", "items", "entries", "details", "sale_lines"
    )
    return (
        str(waybill_no) if waybill_no is not None else None,
        str(order_no) if order_no is not None else None,
        lines,
    )


# ---------------------------------------------------------------------------
# Sales reports
# ---------------------------------------------------------------------------


@router.post("/api/consignment/sales", status_code=201)
@router.post("/api/consignment/sale-reports", status_code=201)
@router.post("/api/store/consignment/sales", status_code=201)
def create_sale(
    body: dict[str, Any], response: Response, db: DbConn
) -> dict[str, Any]:
    sale_no = svc.orders.first_key(
        body, "sale_no", "saleNo", "sale_id", "saleId", "id", "report_no"
    )
    waybill_no, order_no, lines = _sale_ref(body)
    rep, replayed = svc.record_sale(
        db, sale_no, waybill_no=waybill_no, order_no=order_no, raw_lines=lines
    )
    response.status_code = 200 if replayed else 201
    response.headers["X-Idempotent-Replay"] = "true" if replayed else "false"
    return {**_envelope(rep, "sale"), "replayed": replayed}


@router.get("/api/consignment/sales")
@router.get("/api/consignment/sale-reports")
def list_sales(
    db: DbConn,
    store_code: str | None = Query(default=None),
    order_no: str | None = Query(default=None),
    waybill_no: str | None = Query(default=None),
) -> dict[str, Any]:
    sales = svc.list_sales(
        db, store_code=store_code, order_no=order_no, waybill_no=waybill_no
    )
    return {"sales": sales, "items": sales, "count": len(sales)}


@router.get("/api/consignment/sales/{sale_no}")
@router.get("/api/consignment/sale-reports/{sale_no}")
def get_sale(sale_no: str, db: DbConn) -> dict[str, Any]:
    return _envelope(svc.get_sale(db, sale_no), "sale")


# ---------------------------------------------------------------------------
# Corrections
# ---------------------------------------------------------------------------


@router.post("/api/consignment/corrections", status_code=201)
@router.post("/api/consignment/sale-corrections", status_code=201)
def create_correction(
    body: dict[str, Any], response: Response, db: DbConn
) -> dict[str, Any]:
    correction_no = svc.orders.first_key(
        body,
        "correction_no",
        "correctionNo",
        "correction_id",
        "correctionId",
        "id",
        "adjustment_no",
    )
    sale_no = svc.orders.first_key(
        body, "sale_no", "saleNo", "sale_id", "saleId", "original_sale_no"
    )
    lines = svc.orders.first_key(
        body, "lines", "items", "entries", "details"
    )
    rep, replayed = svc.record_correction(
        db, correction_no, sale_no=sale_no, raw_lines=lines
    )
    response.status_code = 200 if replayed else 201
    response.headers["X-Idempotent-Replay"] = "true" if replayed else "false"
    return {**_envelope(rep, "correction"), "replayed": replayed}


@router.get("/api/consignment/corrections")
@router.get("/api/consignment/sale-corrections")
def list_corrections(
    db: DbConn,
    store_code: str | None = Query(default=None),
    order_no: str | None = Query(default=None),
    sale_no: str | None = Query(default=None),
) -> dict[str, Any]:
    corrections = svc.list_corrections(
        db, store_code=store_code, order_no=order_no, sale_no=sale_no
    )
    return {"corrections": corrections, "items": corrections, "count": len(corrections)}


@router.get("/api/consignment/corrections/{correction_no}")
def get_correction(correction_no: str, db: DbConn) -> dict[str, Any]:
    return _envelope(svc.get_correction(db, correction_no), "correction")


# ---------------------------------------------------------------------------
# Consignment returns (unsold + sold)
# ---------------------------------------------------------------------------


@router.post("/api/consignment/returns", status_code=201)
@router.post("/api/store/consignment/returns", status_code=201)
def create_consignment_return(
    body: dict[str, Any], response: Response, db: DbConn
) -> dict[str, Any]:
    return_no = svc.orders.first_key(
        body, "return_no", "returnNo", "return_id", "returnId", "id", "receipt_no"
    )
    waybill_no, order_no, lines = _sale_ref(body)
    declared_total = svc.orders.first_key(
        body, "total_units", "totalUnits", "total", "quantity", "qty"
    )
    rep, replayed = svc.record_consignment_return(
        db,
        return_no,
        waybill_no=waybill_no,
        order_no=order_no,
        raw_lines=lines,
        declared_total=declared_total,
    )
    response.status_code = 200 if replayed else 201
    response.headers["X-Idempotent-Replay"] = "true" if replayed else "false"
    return {**_envelope(rep, "consignment_return"), "replayed": replayed}


@router.get("/api/consignment/returns")
def list_consignment_returns(
    db: DbConn,
    store_code: str | None = Query(default=None),
    order_no: str | None = Query(default=None),
    waybill_no: str | None = Query(default=None),
) -> dict[str, Any]:
    returns = svc.list_consignment_returns(
        db, store_code=store_code, order_no=order_no, waybill_no=waybill_no
    )
    return {"returns": returns, "items": returns, "count": len(returns)}


@router.get("/api/consignment/returns/{return_no}")
def get_consignment_return(return_no: str, db: DbConn) -> dict[str, Any]:
    return _envelope(
        svc.get_consignment_return(db, return_no), "consignment_return"
    )


# ---------------------------------------------------------------------------
# Settlement bills
# ---------------------------------------------------------------------------


@router.post("/api/consignment/settlements", status_code=201)
@router.post("/api/consignment/bills", status_code=201)
@router.post("/api/finance/consignment-settlements", status_code=201)
def create_settlement(
    body: dict[str, Any], response: Response, db: DbConn
) -> dict[str, Any]:
    settlement_no = svc.orders.first_key(
        body,
        "settlement_no",
        "settlementNo",
        "settlement_id",
        "settlementId",
        "bill_no",
        "billNo",
        "id",
    )
    store_code = svc.orders.first_key(
        body, "store_code", "storeCode", "store_id", "storeId", "store"
    )
    rep, replayed, created = svc.create_settlement(db, settlement_no, store_code)
    if not created and not replayed:
        # No pending items: no bill row exists; signal 200 + no_pending_items.
        response.status_code = 200
        response.headers["X-Settlement-Created"] = "false"
        response.headers["X-Idempotent-Replay"] = "false"
        return {**_envelope(rep, "settlement"), "replayed": False, "created": False}
    response.status_code = 200 if replayed else 201
    response.headers["X-Settlement-Created"] = "true"
    response.headers["X-Idempotent-Replay"] = "true" if replayed else "false"
    return {**_envelope(rep, "settlement"), "replayed": replayed, "created": created}


@router.get("/api/consignment/settlements")
@router.get("/api/consignment/bills")
def list_settlements(
    db: DbConn, store_code: str | None = Query(default=None)
) -> dict[str, Any]:
    settlements = svc.list_settlements(db, store_code=store_code)
    return {
        "settlements": settlements,
        "items": settlements,
        "count": len(settlements),
    }


@router.get("/api/consignment/settlements/{settlement_no}")
@router.get("/api/consignment/bills/{settlement_no}")
def get_settlement(settlement_no: str, db: DbConn) -> dict[str, Any]:
    return _envelope(svc.get_settlement(db, settlement_no), "settlement")


@router.get("/api/consignment/stores/{store_code}/pending")
def get_store_pending(store_code: str, db: DbConn) -> dict[str, Any]:
    return svc.pending_summary(db, store_code)


# ---------------------------------------------------------------------------
# Waybill quantity read model
# ---------------------------------------------------------------------------


@router.get("/api/consignment/waybills/{waybill_no}/status")
@router.get("/api/consignment/waybills/{waybill_no}")
def get_waybill_status_by_no(waybill_no: str, db: DbConn) -> dict[str, Any]:
    return _envelope(svc.waybill_status(db, waybill_no=waybill_no), "waybill")


@router.get("/api/consignment/orders/{order_no}/waybill-status")
@router.get("/api/consignment/orders/{order_no}/status")
def get_waybill_status_by_order(order_no: str, db: DbConn) -> dict[str, Any]:
    return _envelope(svc.waybill_status(db, order_no=order_no), "waybill")
