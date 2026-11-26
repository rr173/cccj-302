"""FastAPI application exposing the v2, old v1, group, and channel APIs."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse

from . import service
from .consignment_api import router as consignment_router
from .database import init_db
from .orders_api import router as orders_router
from .models import (
    GroupDefaultRequest,
    NewPublicationPatchRequest,
    OldSaveRequest,
    PublicationCreateRequest,
    RegionChoiceRequest,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db(seed_demo=True)
    yield


app = FastAPI(
    title="Publication distribution rules — old/new HTTP APIs",
    version="1.0.0",
    description=(
        "One SQLite-backed rule model with a new raw-choice API, an old "
        "boolean form API, group defaults, and a channel read model."
    ),
    lifespan=lifespan,
)

app.include_router(orders_router)
app.include_router(consignment_router)

# Initialize at import time too, so ``TestClient(app)`` used without a
# ``with`` block still sees the schema. Idempotent; the lifespan calls it
# again on real startup.
init_db(seed_demo=True)


@app.exception_handler(service.ApiError)
async def api_error_handler(_: Request, exc: service.ApiError) -> JSONResponse:
    content: dict[str, object] = {
        "error": exc.code,
        "message": exc.message,
    }
    if exc.details:
        content["details"] = exc.details
    return JSONResponse(status_code=exc.status_code, content=content)


def get_db() -> Iterator[sqlite3.Connection]:
    from .database import connect

    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


Db = Annotated[sqlite3.Connection, Depends(get_db)]
ReaderId = Annotated[str | None, Header(alias="X-Reader-Id")]


@app.get("/")
def root() -> dict[str, object]:
    return {
        "service": "distribution-rules",
        "endpoints": {
            "new_get": "/api/v2/publications/{publication_id}",
            "new_patch": "/api/v2/publications/{publication_id}",
            "new_region_put": "/api/v2/publications/{publication_id}/regions/{region_code}/choice",
            "old_form_get": "/api/v1/publications/{publication_id}/form",
            "old_save_post": "/api/v1/publications/{publication_id}/save",
            "channel_rules": "/api/channel/publications/{publication_id}/rules",
            "group_defaults": "/api/group/defaults",
            "group_default_put": "/api/group/regions/{region_code}/default",
            "orders_create": "POST /api/orders",
            "orders_get": "GET /api/orders/{order_no}",
            "orders_list": "GET /api/orders",
            "orders_ship": "POST /api/orders/{order_no}/ship",
            "orders_cancel": "POST /api/orders/{order_no}/cancel",
            "orders_recover_one": "POST /api/orders/{order_no}/recover",
            "recovery_run": "POST /api/admin/recover",
            "issues": "GET/POST /api/issues",
            "issue_stock_in": "POST /api/issues/{issue_id}/stock-in",
            "issue_batches": "GET /api/issues/{issue_id}/batches",
            "recalls": "POST /api/recalls, GET /api/recalls/{recall_id}",
            "issue_recall": "POST /api/issues/{issue_id}/recalls",
            "returns": "POST /api/returns, GET /api/returns",
            "consignment_sales": "POST /api/consignment/sales",
            "consignment_corrections": "POST /api/consignment/corrections",
            "consignment_returns": "POST /api/consignment/returns",
            "consignment_settlements": "POST /api/consignment/settlements",
            "consignment_waybill_status": (
                "GET /api/consignment/waybills/{waybill_no}/status"
            ),
        },
        "reader_header": "X-Reader-Id is required by the old form/save API",
    }


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


# ---------- Group defaults ----------


@app.get("/api/group/defaults")
def get_group_defaults(db: Db) -> dict[str, object]:
    return service.list_group_defaults(db)


@app.put("/api/group/regions/{region_code}/default")
def put_group_default(
    region_code: str, body: GroupDefaultRequest, db: Db
) -> dict[str, object]:
    return service.update_group_default(db, region_code, body.allowed)


# ---------- New API ----------


@app.get("/api/v2/publications")
def list_publications(db: Db) -> dict[str, object]:
    return {"publications": service.list_publications(db)}


@app.post("/api/v2/publications", status_code=201)
def create_publication(body: PublicationCreateRequest, db: Db) -> dict[str, object]:
    return service.create_publication(db, body.id, body.name, body.choices)


@app.get("/api/v2/publications/{publication_id}")
def get_new_publication(publication_id: str, db: Db) -> dict[str, object]:
    return service.get_new_publication(db, publication_id)


@app.patch("/api/v2/publications/{publication_id}")
def patch_new_publication(
    publication_id: str, body: NewPublicationPatchRequest, db: Db
) -> dict[str, object]:
    return service.patch_new_publication(
        db, publication_id, body.name, body.choices
    )


@app.put("/api/v2/publications/{publication_id}/regions/{region_code}/choice")
def put_new_region_choice(
    publication_id: str,
    region_code: str,
    body: RegionChoiceRequest,
    db: Db,
) -> dict[str, object]:
    return service.patch_new_publication(
        db, publication_id, choices={region_code: body.raw_choice}
    )


# ---------- Old boolean form API ----------


@app.get("/api/v1/publications/{publication_id}/form")
def get_old_form(
    publication_id: str, db: Db, reader_id: ReaderId = None
) -> dict[str, object]:
    return service.issue_old_form(db, publication_id, reader_id or "")


@app.post("/api/v1/publications/{publication_id}/save")
def post_old_save(
    publication_id: str,
    body: OldSaveRequest,
    db: Db,
    reader_id: ReaderId = None,
) -> dict[str, object]:
    return service.save_old_form(
        db,
        publication_id,
        reader_id,
        body.credential,
        body.name,
        body.regions,
    )


# ---------- Channel-facing read API ----------


@app.get("/api/channel/publications/{publication_id}/rules")
def get_channel_rules(publication_id: str, db: Db) -> dict[str, object]:
    return service.get_channel_rules(db, publication_id)
