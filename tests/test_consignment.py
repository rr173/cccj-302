"""Behavior + concurrency tests for the consignment (寄售) flow.

Covers: consignment order creation/idempotency (store + fixed prices are part
of the compared content), sales reports against frozen waybill packing,
partial corrections, mixed unsold/sold returns, store settlement bills
(immutable, idempotent, zero/negative totals), the per-waybill quantity
invariant under recall returns and concurrent posting, and persistence across
a service restart.
"""

from __future__ import annotations

import os
import tempfile
import threading
import uuid
from pathlib import Path

import pytest

_TMP_DIR = tempfile.TemporaryDirectory(prefix="consignment-tests-")
os.environ["RULES_DB"] = str(Path(_TMP_DIR.name) / "consignment.db")
os.environ["CARRIER_MODE"] = "embedded"
os.environ.pop("CARRIER_BASE_URL", None)

from fastapi.testclient import TestClient  # noqa: E402

from app import consignment_service as csvc  # noqa: E402
from app import orders_service as svc  # noqa: E402
from app.database import connect, init_db  # noqa: E402
from app.main import app  # noqa: E402

init_db(seed_demo=True)


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def clean_tables():
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        for table in (
            "consignment_settlement_entries",
            "consignment_settlements",
            "consignment_return_lines",
            "consignment_returns",
            "consignment_correction_lines",
            "consignment_corrections",
            "consignment_sale_lines",
            "consignment_sales",
            "consignment_prices",
            "consignment_orders",
            "return_lines",
            "returns",
            "shipments",
            "shipment_allocations",
            "recalls",
            "issue_batches",
            "stock_movements",
            "order_lines",
            "replenishment_orders",
            "carrier_decisions",
            "issues",
        ):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("COMMIT")
    finally:
        conn.close()
    yield


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def new_publication(client: TestClient) -> str:
    pid = "pub" + uuid.uuid4().hex[:12]
    r = client.post(
        "/api/v2/publications",
        json={"id": pid, "name": "刊物 " + pid, "choices": {"CN": "allow"}},
    )
    assert r.status_code == 201, r.text
    return pid


def stock_issue(client: TestClient, batches: dict[str | None, int]) -> str:
    pid = new_publication(client)
    iid = "I-" + uuid.uuid4().hex[:10]
    client.post(
        "/api/issues",
        json={"id": iid, "publication_id": pid, "label": "第1期"},
    )
    for batch_no, amount in batches.items():
        payload: dict = {"amount": amount}
        if batch_no is not None:
            payload["batch_no"] = batch_no
        r = client.post(f"/api/issues/{iid}/stock-in", json=payload)
        assert r.status_code == 200, r.text
    return iid


def consignment_order(
    client: TestClient,
    iid: str,
    *,
    order_no: str,
    qty: int,
    store: str = "ST-1",
    price: int = 100,
    region: str = "CN",
) -> str:
    r = client.post(
        "/api/orders",
        json={
            "order_no": order_no,
            "region_code": region,
            "consignment": {"store_code": store, "prices": {iid: price}},
            "lines": [{"issue_id": iid, "quantity": qty}],
        },
    )
    assert r.status_code == 201, r.text
    return order_no


def ship(client: TestClient, order_no: str) -> str:
    r = client.post(f"/api/orders/{order_no}/ship")
    assert r.status_code == 200, r.text
    return r.json()["waybill_no"]


def counters(client: TestClient, order_no: str) -> dict:
    body = client.get(
        f"/api/consignment/orders/{order_no}/waybill-status"
    ).json()
    return body["items"][0]


# ---------------------------------------------------------------------------
# Consignment order creation / idempotency
# ---------------------------------------------------------------------------


def test_consignment_order_carries_store_and_fixed_prices(client):
    iid = stock_issue(client, {"B1": 5})
    no = consignment_order(client, iid, order_no="CO-1", qty=3, price=120)
    order = client.get(f"/api/orders/{no}").json()
    assert order["is_consignment"] is True
    assert order["consignment"]["store_code"] == "ST-1"
    assert order["consignment"]["prices"] == {iid: 120}
    assert order["lines"][0]["consignment_unit_price_cents"] == 120


def test_ordinary_order_is_not_consignment(client):
    iid = stock_issue(client, {"B1": 2})
    r = client.post(
        "/api/orders",
        json={
            "order_no": "PO-1",
            "region_code": "CN",
            "lines": [{"issue_id": iid, "quantity": 1}],
        },
    )
    assert r.status_code == 201
    rep = r.json()
    assert rep["is_consignment"] is False and rep["consignment"] is None


def test_consignment_requires_price_for_every_line(client):
    iid = stock_issue(client, {"B1": 5})
    r = client.post(
        "/api/orders",
        json={
            "order_no": "CO-BAD",
            "region_code": "CN",
            "consignment": {"store_code": "ST-1", "prices": {}},
            "lines": [{"issue_id": iid, "quantity": 1}],
        },
    )
    assert r.status_code == 422
    assert r.json()["error"] == "missing_consignment_price"


def test_consignment_price_must_be_positive_integer(client):
    iid = stock_issue(client, {"B1": 5})
    for bad in (0, -5, "x", 1.5, True):
        r = client.post(
            "/api/orders",
            json={
                "order_no": f"CO-BAD-{uuid.uuid4().hex[:6]}",
                "region_code": "CN",
                "consignment": {"store_code": "ST-1", "prices": {iid: bad}},
                "lines": [{"issue_id": iid, "quantity": 1}],
            },
        )
        assert r.status_code == 422, bad


def test_consignment_replay_and_store_or_price_conflict(client):
    iid = stock_issue(client, {"B1": 6})
    payload = {
        "order_no": "CO-IDEM",
        "region_code": "CN",
        "consignment": {"store_code": "ST-1", "prices": {iid: 100}},
        "lines": [{"issue_id": iid, "quantity": 2}],
    }
    r1 = client.post("/api/orders", json=payload)
    assert r1.status_code == 201
    r2 = client.post("/api/orders", json=payload)
    assert r2.status_code == 200
    assert r2.headers["X-Idempotent-Replay"] == "true"
    assert r1.json() == r2.json()

    for mutate in (
        {"store_code": "ST-2", "prices": {iid: 100}},
        {"store_code": "ST-1", "prices": {iid: 200}},
    ):
        changed = dict(payload)
        changed["consignment"] = mutate
        r = client.post("/api/orders", json=changed)
        assert r.status_code == 409
        assert r.json()["error"] == "order_content_conflict"


def test_flat_and_per_line_consignment_spellings(client):
    iid = stock_issue(client, {"B1": 4})
    r = client.post(
        "/api/orders",
        json={
            "order_no": "CO-FLAT",
            "region_code": "CN",
            "store_code": "ST-7",
            "lines": [
                {"issue_id": iid, "quantity": 2, "unit_price_cents": 88}
            ],
        },
    )
    assert r.status_code == 201, r.text
    rep = r.json()
    assert rep["consignment"]["store_code"] == "ST-7"
    assert rep["consignment"]["prices"] == {iid: 88}


# ---------------------------------------------------------------------------
# Sales reports
# ---------------------------------------------------------------------------


def test_only_shipped_consignment_can_report_sales(client):
    iid = stock_issue(client, {"B1": 4})
    consignment_order(client, iid, order_no="CO-1", qty=2)
    # reserved (not shipped)
    r = client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 1}],
        },
    )
    assert r.status_code == 409
    assert r.json()["error"] == "consignment_not_shipped"

    # ordinary shipped order cannot report
    client.post(
        "/api/orders",
        json={
            "order_no": "PO-1",
            "region_code": "CN",
            "lines": [{"issue_id": iid, "quantity": 1}],
        },
    )
    ship(client, "PO-1")
    r = client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-2",
            "order_no": "PO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 1}],
        },
    )
    assert r.status_code == 409
    assert r.json()["error"] == "not_a_consignment_order"


def test_sale_uses_order_price_and_caps_at_reportable(client):
    iid = stock_issue(client, {"B1": 5})
    consignment_order(client, iid, order_no="CO-1", qty=5, price=150)
    ship(client, "CO-1")
    r = client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 3}],
        },
    )
    assert r.status_code == 201
    body = r.json()
    assert body["total_units"] == 3
    assert body["lines"][0]["unit_price_cents"] == 150
    assert body["total_amount_cents"] == 450

    st = counters(client, "CO-1")
    assert st["net_sold"] == 3 and st["reportable"] == 2 and st["recovered"] == 0

    r = client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-2",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 3}],
        },
    )
    assert r.status_code == 409
    assert r.json()["error"] == "sale_exceeds_reportable"
    assert r.json()["details"]["reportable"] == 2


def test_sale_cannot_borrow_batch_or_waybill(client):
    iid = stock_issue(client, {"B1": 4, "B2": 4})
    # Two stores, each ships only from B1 (B1 has the oldest stock).
    consignment_order(client, iid, order_no="CO-A", qty=2, store="ST-A")
    consignment_order(client, iid, order_no="CO-B", qty=2, store="ST-B")
    wb_a = ship(client, "CO-A")
    ship(client, "CO-B")

    # Unknown batch on this waybill.
    r = client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-A",
            "waybill_no": wb_a,
            "lines": [{"issue_id": iid, "batch_no": "B2", "quantity": 1}],
        },
    )
    assert r.status_code == 409
    assert r.json()["error"] == "batch_not_on_waybill"

    # Store B cannot report against store A's waybill.
    r = client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-BORROW",
            "waybill_no": wb_a,
            "store_code": "ST-B",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 1}],
        },
    )
    # The waybill resolves to CO-A/ST-A; the sale is booked against ST-A,
    # never ST-B, so no cross-store borrowing occurs.
    assert r.status_code == 201
    assert r.json()["store_code"] == "ST-A"


def test_unbatched_goods_counted_separately(client):
    iid = stock_issue(client, {"B1": 3, None: 3})
    consignment_order(client, iid, order_no="CO-1", qty=4)
    ship(client, "CO-1")
    packing = client.get("/api/orders/CO-1").json()["lines"][0]["batches"]
    assert {b["batch_no"] for b in packing} == {"B1", None}

    r = client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [
                {"issue_id": iid, "batch_no": "B1", "quantity": 2},
                {"issue_id": iid, "quantity": 1},
            ],
        },
    )
    assert r.status_code == 201
    status = client.get(
        "/api/consignment/orders/CO-1/waybill-status"
    ).json()
    by_batch = {item["batch_no"]: item for item in status["items"]}
    assert by_batch["B1"]["net_sold"] == 2
    assert by_batch[None]["net_sold"] == 1


def test_sale_replay_conflict_and_invalid_line_whole_doc(client):
    iid = stock_issue(client, {"B1": 5})
    consignment_order(client, iid, order_no="CO-1", qty=4)
    ship(client, "CO-1")
    payload = {
        "sale_no": "SL-1",
        "order_no": "CO-1",
        "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 2}],
    }
    r1 = client.post("/api/consignment/sales", json=payload)
    assert r1.status_code == 201
    r2 = client.post("/api/consignment/sales", json=payload)
    assert r2.status_code == 200 and r2.json()["sale_id"] == r1.json()["sale_id"]

    changed = dict(payload)
    changed["lines"] = [{"issue_id": iid, "batch_no": "B1", "quantity": 3}]
    r3 = client.post("/api/consignment/sales", json=changed)
    assert r3.status_code == 409
    assert r3.json()["error"] == "sale_content_conflict"

    # One invalid line rejects the whole document; no partial posting.
    before = client.get("/api/consignment/sales").json()["count"]
    r4 = client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-BAD",
            "order_no": "CO-1",
            "lines": [
                {"issue_id": iid, "batch_no": "B1", "quantity": 1},
                {"issue_id": iid, "batch_no": "NOPE", "quantity": 1},
            ],
        },
    )
    assert r4.status_code == 409
    assert client.get("/api/consignment/sales").json()["count"] == before
    assert client.get("/api/consignment/sales/SL-BAD").status_code == 404


def test_sale_quantities_must_be_positive_integers(client):
    iid = stock_issue(client, {"B1": 5})
    consignment_order(client, iid, order_no="CO-1", qty=4)
    ship(client, "CO-1")
    for bad in (0, -1, "x", 2.5):
        r = client.post(
            "/api/consignment/sales",
            json={
                "sale_no": f"SL-{uuid.uuid4().hex[:6]}",
                "order_no": "CO-1",
                "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": bad}],
            },
        )
        assert r.status_code == 422


# ---------------------------------------------------------------------------
# Corrections
# ---------------------------------------------------------------------------


def test_correction_partially_reduces_sale_and_frees_reportable(client):
    iid = stock_issue(client, {"B1": 5})
    consignment_order(client, iid, order_no="CO-1", qty=5, price=100)
    ship(client, "CO-1")
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 4}],
        },
    )
    r = client.post(
        "/api/consignment/corrections",
        json={
            "correction_no": "CR-1",
            "sale_no": "SL-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 3}],
        },
    )
    assert r.status_code == 201
    assert r.json()["total_amount_cents"] == -300
    # Original sale record is untouched.
    sale = client.get("/api/consignment/sales/SL-1").json()
    assert sale["lines"][0]["quantity"] == 4

    st = counters(client, "CO-1")
    assert st["gross_sold"] == 4 and st["corrected"] == 3
    assert st["net_sold"] == 1 and st["reportable"] == 4

    # The freed slack can be sold again.
    r = client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-2",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 3}],
        },
    )
    assert r.status_code == 201


def test_correction_cannot_reverse_more_than_sale(client):
    iid = stock_issue(client, {"B1": 5})
    consignment_order(client, iid, order_no="CO-1", qty=5)
    ship(client, "CO-1")
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 2}],
        },
    )
    r = client.post(
        "/api/consignment/corrections",
        json={
            "correction_no": "CR-1",
            "sale_no": "SL-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 3}],
        },
    )
    assert r.status_code == 409
    assert r.json()["error"] == "correction_exceeds_sale"


def test_correction_and_sold_return_share_reversible_budget(client):
    iid = stock_issue(client, {"B1": 5})
    consignment_order(client, iid, order_no="CO-1", qty=5)
    ship(client, "CO-1")
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 4}],
        },
    )
    client.post(
        "/api/consignment/corrections",
        json={
            "correction_no": "CR-1",
            "sale_no": "SL-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 2}],
        },
    )
    # Reversible budget left on SL-1 = 2.
    r = client.post(
        "/api/consignment/returns",
        json={
            "return_no": "RT-1",
            "order_no": "CO-1",
            "lines": [
                {
                    "kind": "sold",
                    "issue_id": iid,
                    "batch_no": "B1",
                    "quantity": 3,
                    "sale_no": "SL-1",
                }
            ],
        },
    )
    assert r.status_code == 409
    assert r.json()["error"] == "sold_return_exceeds_sale"
    assert r.json()["details"]["remaining_reversible"] == 2

    r = client.post(
        "/api/consignment/returns",
        json={
            "return_no": "RT-1",
            "order_no": "CO-1",
            "lines": [
                {
                    "kind": "sold",
                    "issue_id": iid,
                    "batch_no": "B1",
                    "quantity": 2,
                    "sale_no": "SL-1",
                }
            ],
        },
    )
    assert r.status_code == 201
    # Budget fully consumed: another correction is now rejected too.
    r = client.post(
        "/api/consignment/corrections",
        json={
            "correction_no": "CR-2",
            "sale_no": "SL-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 1}],
        },
    )
    assert r.status_code == 409
    assert r.json()["error"] == "correction_exceeds_sale"


def test_correction_replay_and_conflict(client):
    iid = stock_issue(client, {"B1": 5})
    consignment_order(client, iid, order_no="CO-1", qty=5)
    ship(client, "CO-1")
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 4}],
        },
    )
    payload = {
        "correction_no": "CR-1",
        "sale_no": "SL-1",
        "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 1}],
    }
    assert client.post("/api/consignment/corrections", json=payload).status_code == 201
    r2 = client.post("/api/consignment/corrections", json=payload)
    assert r2.status_code == 200 and r2.headers["X-Idempotent-Replay"] == "true"
    changed = dict(payload)
    changed["lines"] = [{"issue_id": iid, "batch_no": "B1", "quantity": 2}]
    r3 = client.post("/api/consignment/corrections", json=changed)
    assert r3.status_code == 409
    assert r3.json()["error"] == "correction_content_conflict"


# ---------------------------------------------------------------------------
# Consignment returns
# ---------------------------------------------------------------------------


def test_mixed_unsold_and_sold_return(client):
    iid = stock_issue(client, {"B1": 6})
    consignment_order(client, iid, order_no="CO-1", qty=6, price=100)
    ship(client, "CO-1")
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 4}],
        },
    )
    r = client.post(
        "/api/consignment/returns",
        json={
            "return_no": "RT-1",
            "order_no": "CO-1",
            "total_units": 3,
            "lines": [
                {"kind": "unsold", "issue_id": iid, "batch_no": "B1", "quantity": 1},
                {
                    "kind": "sold",
                    "issue_id": iid,
                    "batch_no": "B1",
                    "quantity": 2,
                    "sale_no": "SL-1",
                },
            ],
        },
    )
    assert r.status_code == 201
    body = r.json()
    assert body["unsold_units"] == 1 and body["sold_units"] == 2
    # Only the sold part moves money.
    assert body["total_amount_cents"] == -200

    st = counters(client, "CO-1")
    assert st["gross_sold"] == 4
    assert st["sold_returns"] == 2 and st["unsold_returns"] == 1
    assert st["net_sold"] == 2 and st["recovered"] == 3
    assert st["net_sold"] + st["recovered"] == 5
    assert st["reportable"] == 1


def test_sold_return_requires_matching_sale(client):
    iid = stock_issue(client, {"B1": 4})
    consignment_order(client, iid, order_no="CO-1", qty=4)
    ship(client, "CO-1")
    # Missing sale_no.
    r = client.post(
        "/api/consignment/returns",
        json={
            "return_no": "RT-1",
            "order_no": "CO-1",
            "lines": [
                {"kind": "sold", "issue_id": iid, "batch_no": "B1", "quantity": 1}
            ],
        },
    )
    assert r.status_code == 422
    assert r.json()["error"] == "sold_return_requires_sale"

    # Unknown sale.
    r = client.post(
        "/api/consignment/returns",
        json={
            "return_no": "RT-2",
            "order_no": "CO-1",
            "lines": [
                {
                    "kind": "sold",
                    "issue_id": iid,
                    "batch_no": "B1",
                    "quantity": 1,
                    "sale_no": "GHOST",
                }
            ],
        },
    )
    assert r.status_code == 404

    # Sale of another store/waybill cannot be referenced.
    iid2 = stock_issue(client, {"B1": 2})
    consignment_order(client, iid2, order_no="CO-2", qty=1, store="ST-2")
    ship(client, "CO-2")
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-OTHER",
            "order_no": "CO-2",
            "lines": [{"issue_id": iid2, "batch_no": "B1", "quantity": 1}],
        },
    )
    r = client.post(
        "/api/consignment/returns",
        json={
            "return_no": "RT-3",
            "order_no": "CO-1",
            "lines": [
                {
                    "kind": "sold",
                    "issue_id": iid,
                    "batch_no": "B1",
                    "quantity": 1,
                    "sale_no": "SL-OTHER",
                }
            ],
        },
    )
    assert r.status_code == 409
    assert r.json()["error"] == "sale_not_for_waybill"


def test_unsold_return_only_consumes_reportable_and_never_money(client):
    iid = stock_issue(client, {"B1": 5})
    consignment_order(client, iid, order_no="CO-1", qty=5, price=100)
    ship(client, "CO-1")
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 4}],
        },
    )
    r = client.post(
        "/api/consignment/returns",
        json={
            "return_no": "RT-1",
            "order_no": "CO-1",
            "lines": [
                {"kind": "unsold", "issue_id": iid, "batch_no": "B1", "quantity": 1}
            ],
        },
    )
    assert r.status_code == 201
    assert r.json()["total_amount_cents"] == 0
    st = counters(client, "CO-1")
    assert st["net_sold"] == 4 and st["recovered"] == 1 and st["reportable"] == 0

    # Returned copies never become reportable/orderable again.
    r = client.post(
        "/api/consignment/returns",
        json={
            "return_no": "RT-2",
            "order_no": "CO-1",
            "lines": [
                {"kind": "unsold", "issue_id": iid, "batch_no": "B1", "quantity": 1}
            ],
        },
    )
    assert r.status_code == 409
    assert r.json()["error"] == "return_exceeds_shipped"


def test_return_replay_conflict_and_invalid_line_whole_doc(client):
    iid = stock_issue(client, {"B1": 5})
    consignment_order(client, iid, order_no="CO-1", qty=5)
    ship(client, "CO-1")
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 3}],
        },
    )
    payload = {
        "return_no": "RT-1",
        "order_no": "CO-1",
        "lines": [
            {"kind": "unsold", "issue_id": iid, "batch_no": "B1", "quantity": 1}
        ],
    }
    assert client.post("/api/consignment/returns", json=payload).status_code == 201
    r2 = client.post("/api/consignment/returns", json=payload)
    assert r2.status_code == 200 and r2.headers["X-Idempotent-Replay"] == "true"

    changed = dict(payload)
    changed["lines"] = [
        {"kind": "unsold", "issue_id": iid, "batch_no": "B1", "quantity": 2}
    ]
    r3 = client.post("/api/consignment/returns", json=changed)
    assert r3.status_code == 409
    assert r3.json()["error"] == "consignment_return_content_conflict"

    # An invalid line rejects the whole document.
    before = client.get("/api/consignment/returns").json()["count"]
    r4 = client.post(
        "/api/consignment/returns",
        json={
            "return_no": "RT-BAD",
            "order_no": "CO-1",
            "lines": [
                {"kind": "unsold", "issue_id": iid, "batch_no": "B1", "quantity": 1},
                {"kind": "weird", "issue_id": iid, "batch_no": "B1", "quantity": 1},
            ],
        },
    )
    assert r4.status_code == 422
    assert client.get("/api/consignment/returns").json()["count"] == before


# ---------------------------------------------------------------------------
# Recall interplay
# ---------------------------------------------------------------------------


def test_recall_itself_does_not_touch_money(client):
    iid = stock_issue(client, {"B1": 5})
    consignment_order(client, iid, order_no="CO-1", qty=5, price=100)
    ship(client, "CO-1")
    client.post(
        "/api/recalls",
        json={"issue_id": iid, "batch_no": "B1", "reason": "印错"},
    )
    # No settlement items exist purely because of the recall.
    pending = client.get(
        "/api/consignment/stores/ST-1/pending"
    ).json()
    assert pending["pending_total_amount_cents"] == 0
    assert pending["has_pending_items"] is False


def test_warehouse_recall_return_respects_consignment_invariant(client):
    iid = stock_issue(client, {"B1": 5})
    consignment_order(client, iid, order_no="CO-1", qty=5, price=100)
    wb = ship(client, "CO-1")
    rid = client.post(
        "/api/recalls", json={"issue_id": iid, "batch_no": "B1"}
    ).json()["recall_id"]
    # Sell 4: only 1 physical copy remains reportable.
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 4}],
        },
    )
    r = client.post(
        "/api/returns",
        json={
            "return_no": "WRET-1",
            "recall_id": rid,
            "waybill_no": wb,
            "lines": [{"quantity": 2}],
        },
    )
    assert r.status_code == 409
    assert r.json()["error"] == "return_exceeds_shipped"
    assert r.json()["details"]["reportable"] == 1

    # One physical copy can still come back through the warehouse flow.
    r = client.post(
        "/api/returns",
        json={
            "return_no": "WRET-2",
            "recall_id": rid,
            "waybill_no": wb,
            "lines": [{"quantity": 1}],
        },
    )
    assert r.status_code == 201
    st = counters(client, "CO-1")
    assert st["recall_returns"] == 1 and st["recovered"] == 1
    assert st["net_sold"] + st["recovered"] == 5 and st["reportable"] == 0

    # Warehouse return carries no money: still only the sale is pending.
    pending = client.get("/api/consignment/stores/ST-1/pending").json()
    assert pending["pending_sale_lines"] == 1
    assert pending["pending_sold_return_lines"] == 0


# ---------------------------------------------------------------------------
# Settlements
# ---------------------------------------------------------------------------


def test_settlement_bill_covers_all_pending_items(client):
    iid = stock_issue(client, {"B1": 10})
    consignment_order(client, iid, order_no="CO-1", qty=8, price=100)
    ship(client, "CO-1")
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 5}],
        },
    )
    client.post(
        "/api/consignment/corrections",
        json={
            "correction_no": "CR-1",
            "sale_no": "SL-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 1}],
        },
    )
    client.post(
        "/api/consignment/returns",
        json={
            "return_no": "RT-1",
            "order_no": "CO-1",
            "lines": [
                {
                    "kind": "sold",
                    "issue_id": iid,
                    "batch_no": "B1",
                    "quantity": 2,
                    "sale_no": "SL-1",
                }
            ],
        },
    )
    r = client.post(
        "/api/consignment/settlements",
        json={"settlement_no": "ST-1", "store_code": "ST-1"},
    )
    assert r.status_code == 201
    bill = r.json()
    # 500 - 100 - 200 = 200
    assert bill["total_amount_cents"] == 200
    assert bill["entry_count"] == 3
    sources = {e["source_type"]: e for e in bill["entries"]}
    assert sources["sale"]["source_doc_no"] == "SL-1"
    assert sources["sale"]["amount_cents"] == 500
    assert sources["correction"]["source_doc_no"] == "CR-1"
    assert sources["correction"]["amount_cents"] == -100
    assert sources["sold_return"]["source_doc_no"] == "RT-1"
    assert sources["sold_return"]["amount_cents"] == -200
    for entry in bill["entries"]:
        assert entry["waybill_no"] and entry["order_no"] == "CO-1"

    # Everything is now marked settled.
    pending = client.get("/api/consignment/stores/ST-1/pending").json()
    assert pending["has_pending_items"] is False


def test_settlement_replay_store_conflict_and_no_pending(client):
    iid = stock_issue(client, {"B1": 5})
    consignment_order(client, iid, order_no="CO-1", qty=3)
    ship(client, "CO-1")
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 2}],
        },
    )
    payload = {"settlement_no": "ST-1", "store_code": "ST-1"}
    r1 = client.post("/api/consignment/settlements", json=payload)
    assert r1.status_code == 201
    r2 = client.post("/api/consignment/settlements", json=payload)
    assert r2.status_code == 200
    assert r2.json()["settlement_id"] == r1.json()["settlement_id"]

    r3 = client.post(
        "/api/consignment/settlements",
        json={"settlement_no": "ST-1", "store_code": "ST-OTHER"},
    )
    assert r3.status_code == 409
    assert r3.json()["error"] == "settlement_store_conflict"

    r4 = client.post(
        "/api/consignment/settlements",
        json={"settlement_no": "ST-EMPTY", "store_code": "ST-1"},
    )
    assert r4.status_code == 200
    assert r4.json()["created"] is False
    assert r4.json()["message"] == "no_pending_items"
    # The number stays free and succeeds once pending items appear.
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-2",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 1}],
        },
    )
    r5 = client.post(
        "/api/consignment/settlements",
        json={"settlement_no": "ST-EMPTY", "store_code": "ST-1"},
    )
    assert r5.status_code == 201 and r5.json()["entry_count"] == 1


def test_zero_and_negative_bill_totals_allowed(client):
    iid = stock_issue(client, {"B1": 5})
    consignment_order(client, iid, order_no="CO-1", qty=4, price=100)
    ship(client, "CO-1")
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 2}],
        },
    )
    # Zero total: sale 2 corrected away entirely.
    client.post(
        "/api/consignment/corrections",
        json={
            "correction_no": "CR-1",
            "sale_no": "SL-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 2}],
        },
    )
    zero = client.post(
        "/api/consignment/settlements",
        json={"settlement_no": "ST-ZERO", "store_code": "ST-1"},
    ).json()
    assert zero["total_amount_cents"] == 0 and zero["entry_count"] == 2

    # Negative total: a later correction referencing the already-billed sale.
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-2",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 1}],
        },
    )
    client.post(
        "/api/consignment/settlements",
        json={"settlement_no": "ST-MID", "store_code": "ST-1"},
    )
    # Re-sell to reopen slack, then correct the previously settled SL-2.
    client.post(
        "/api/consignment/corrections",
        json={
            "correction_no": "CR-2",
            "sale_no": "SL-2",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 1}],
        },
    )
    negative = client.post(
        "/api/consignment/settlements",
        json={"settlement_no": "ST-NEG", "store_code": "ST-1"},
    ).json()
    assert negative["total_amount_cents"] == -100
    # The earlier bills are immutable.
    assert client.get("/api/consignment/settlements/ST-MID").json()[
        "entry_count"
    ] == 1


def test_post_settlement_events_go_to_a_later_bill(client):
    iid = stock_issue(client, {"B1": 8})
    consignment_order(client, iid, order_no="CO-1", qty=6, price=100)
    ship(client, "CO-1")
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 4}],
        },
    )
    first = client.post(
        "/api/consignment/settlements",
        json={"settlement_no": "ST-1", "store_code": "ST-1"},
    ).json()
    assert first["entry_count"] == 1

    # Correction and sold return after the bill; they settle on the next one.
    client.post(
        "/api/consignment/corrections",
        json={
            "correction_no": "CR-1",
            "sale_no": "SL-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 1}],
        },
    )
    client.post(
        "/api/consignment/returns",
        json={
            "return_no": "RT-1",
            "order_no": "CO-1",
            "lines": [
                {
                    "kind": "sold",
                    "issue_id": iid,
                    "batch_no": "B1",
                    "quantity": 1,
                    "sale_no": "SL-1",
                }
            ],
        },
    )
    second = client.post(
        "/api/consignment/settlements",
        json={"settlement_no": "ST-2", "store_code": "ST-1"},
    ).json()
    assert second["entry_count"] == 2
    assert second["total_amount_cents"] == -200
    # First bill is unchanged.
    assert client.get("/api/consignment/settlements/ST-1").json()[
        "total_amount_cents"
    ] == 400


def test_settlement_is_scoped_per_store(client):
    iid = stock_issue(client, {"B1": 10})
    consignment_order(client, iid, order_no="CO-A", qty=2, store="ST-A", price=100)
    consignment_order(client, iid, order_no="CO-B", qty=3, store="ST-B", price=200)
    ship(client, "CO-A")
    ship(client, "CO-B")
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-A",
            "order_no": "CO-A",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 2}],
        },
    )
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-B",
            "order_no": "CO-B",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 3}],
        },
    )
    bill_a = client.post(
        "/api/consignment/settlements",
        json={"settlement_no": "ST-A", "store_code": "ST-A"},
    ).json()
    assert bill_a["total_amount_cents"] == 200
    assert all(e["order_no"] == "CO-A" for e in bill_a["entries"])

    # ST-B is still pending and settles independently.
    pending_b = client.get("/api/consignment/stores/ST-B/pending").json()
    assert pending_b["pending_total_amount_cents"] == 600
    bill_b = client.post(
        "/api/consignment/settlements",
        json={"settlement_no": "ST-B", "store_code": "ST-B"},
    ).json()
    assert bill_b["total_amount_cents"] == 600


# ---------------------------------------------------------------------------
# Waybill read model
# ---------------------------------------------------------------------------


def test_waybill_status_reports_net_sold_recovered_reportable(client):
    iid = stock_issue(client, {"B1": 4, "B2": 3})
    consignment_order(client, iid, order_no="CO-1", qty=6)
    wb = ship(client, "CO-1")
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [
                {"issue_id": iid, "batch_no": "B1", "quantity": 3},
                {"issue_id": iid, "batch_no": "B2", "quantity": 1},
            ],
        },
    )
    client.post(
        "/api/consignment/returns",
        json={
            "return_no": "RT-1",
            "order_no": "CO-1",
            "lines": [
                {"kind": "unsold", "issue_id": iid, "batch_no": "B2", "quantity": 1},
                {
                    "kind": "sold",
                    "issue_id": iid,
                    "batch_no": "B1",
                    "quantity": 1,
                    "sale_no": "SL-1",
                },
            ],
        },
    )
    by_waybill = client.get(
        f"/api/consignment/waybills/{wb}/status"
    ).json()
    by_order = client.get(
        "/api/consignment/orders/CO-1/waybill-status"
    ).json()
    assert by_waybill["waybill_no"] == wb
    assert by_order == by_waybill

    rows = {item["batch_no"]: item for item in by_waybill["items"]}
    # B1 shipped 4: net 2 after the sold return, recovered 1, reportable 1.
    assert rows["B1"]["shipped"] == 4
    assert rows["B1"]["net_sold"] == 2
    assert rows["B1"]["recovered"] == 1
    assert rows["B1"]["reportable"] == 1
    # B2 shipped 2: 1 sold, 1 unsold return -> net 1, recovered 1, none left.
    assert rows["B2"]["shipped"] == 2
    assert rows["B2"]["net_sold"] == 1
    assert rows["B2"]["recovered"] == 1
    assert rows["B2"]["reportable"] == 0
    assert by_waybill["totals"]["net_sold"] == 3
    assert by_waybill["totals"]["recovered"] == 2
    assert by_waybill["totals"]["reportable"] == 1


# ---------------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------------


def test_concurrent_sales_never_exceed_reportable(client):
    iid = stock_issue(client, {"B1": 1})
    consignment_order(client, iid, order_no="CO-1", qty=1)
    ship(client, "CO-1")
    n = 8
    barrier = threading.Barrier(n)
    outcomes: list[tuple[int, str]] = []
    lock = threading.Lock()

    def worker(idx: int):
        conn = connect()
        try:
            barrier.wait()
            try:
                csvc.record_sale(
                    conn,
                    f"SL-RACE-{idx}",
                    order_no="CO-1",
                    raw_lines=[
                        {"issue_id": iid, "batch_no": "B1", "quantity": 1}
                    ],
                )
                outcome = (201, "ok")
            except csvc.ConsignmentError as exc:
                outcome = (exc.status_code, exc.code)
            with lock:
                outcomes.append(outcome)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sum(1 for code, _ in outcomes if code == 201) == 1
    assert all(code in (201, 409) for code, _ in outcomes)
    st = counters(client, "CO-1")
    assert st["gross_sold"] == 1 and st["reportable"] == 0


def test_concurrent_identical_sale_posts_once(client):
    iid = stock_issue(client, {"B1": 5})
    consignment_order(client, iid, order_no="CO-1", qty=5)
    ship(client, "CO-1")
    n = 8
    barrier = threading.Barrier(n)
    replays: list[bool] = []
    lock = threading.Lock()

    def worker():
        conn = connect()
        try:
            barrier.wait()
            _, replayed = csvc.record_sale(
                conn,
                "SL-ONCE",
                order_no="CO-1",
                raw_lines=[
                    {"issue_id": iid, "batch_no": "B1", "quantity": 2}
                ],
            )
            with lock:
                replays.append(replayed)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert replays.count(False) == 1 and replays.count(True) == n - 1
    conn = connect()
    try:
        assert conn.execute(
            "SELECT COUNT(*) c FROM consignment_sales WHERE sale_no = 'SL-ONCE'"
        ).fetchone()["c"] == 1
        assert conn.execute(
            "SELECT COALESCE(SUM(quantity), 0) q FROM consignment_sale_lines"
        ).fetchone()["q"] == 2
    finally:
        conn.close()


def test_concurrent_settlement_same_store_produces_one_bill(client):
    iid = stock_issue(client, {"B1": 6})
    consignment_order(client, iid, order_no="CO-1", qty=4)
    ship(client, "CO-1")
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 4}],
        },
    )
    n = 6
    barrier = threading.Barrier(n)
    flags: list[tuple[bool, bool]] = []
    lock = threading.Lock()

    def worker(idx: int):
        conn = connect()
        try:
            barrier.wait()
            _, replayed, created = csvc.create_settlement(conn, "ST-RACE", "ST-1")
            with lock:
                flags.append((replayed, created))
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Exactly one worker inserts the bill; every other call replays it.
    assert sum(1 for replayed, created in flags if created and not replayed) == 1
    assert sum(1 for replayed, created in flags if replayed and not created) == n - 1
    conn = connect()
    try:
        assert conn.execute(
            "SELECT COUNT(*) c FROM consignment_settlements WHERE settlement_no = 'ST-RACE'"
        ).fetchone()["c"] == 1
        # The sale line is linked to exactly one settlement, exactly once.
        assert conn.execute(
            "SELECT COUNT(*) c FROM consignment_sale_lines "
            "WHERE settlement_id IS NOT NULL"
        ).fetchone()["c"] == 1
    finally:
        conn.close()


def test_concurrent_returns_and_corrections_keep_invariant(client):
    iid = stock_issue(client, {"B1": 10})
    consignment_order(client, iid, order_no="CO-1", qty=10)
    ship(client, "CO-1")
    client.post(
        "/api/consignment/sales",
        json={
            "sale_no": "SL-1",
            "order_no": "CO-1",
            "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 8}],
        },
    )
    n = 10
    barrier = threading.Barrier(n * 2)
    outcomes: list[tuple[int, str]] = []
    lock = threading.Lock()

    def correction_worker(idx: int):
        conn = connect()
        try:
            barrier.wait()
            try:
                csvc.record_correction(
                    conn,
                    f"CR-RACE-{idx}",
                    sale_no="SL-1",
                    raw_lines=[
                        {"issue_id": iid, "batch_no": "B1", "quantity": 1}
                    ],
                )
                code = (201, "ok")
            except csvc.ConsignmentError as exc:
                code = (exc.status_code, exc.code)
            with lock:
                outcomes.append(code)
        finally:
            conn.close()

    def return_worker(idx: int):
        conn = connect()
        try:
            barrier.wait()
            try:
                csvc.record_consignment_return(
                    conn,
                    f"RT-RACE-{idx}",
                    order_no="CO-1",
                    raw_lines=[
                        {"kind": "unsold", "issue_id": iid, "batch_no": "B1",
                         "quantity": 1}
                    ],
                )
                code = (201, "ok")
            except csvc.ConsignmentError as exc:
                code = (exc.status_code, exc.code)
            with lock:
                outcomes.append(code)
        finally:
            conn.close()

    threads = [threading.Thread(target=correction_worker, args=(i,)) for i in range(n)]
    threads += [threading.Thread(target=return_worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    st = counters(client, "CO-1")
    # The waybill invariant can never be violated under any interleaving.
    assert st["net_sold"] + st["recovered"] <= st["shipped"]
    assert st["reportable"] == (
        st["shipped"] - st["net_sold"] - st["recovered"]
    )
    assert st["reportable"] >= 0
    # Reversible budget of the single 8-copy sale line is never overspent.
    assert st["corrected"] + st["sold_returns"] <= 8
    # Every document either posted once or was cleanly rejected.
    assert all(code in (201, 409) for code, _ in outcomes)
    # Cross-check the counters against the actual booked rows.
    conn = connect()
    try:
        booked_corrections = conn.execute(
            "SELECT COALESCE(SUM(quantity), 0) q "
            "FROM consignment_correction_lines"
        ).fetchone()["q"]
        booked_returns = conn.execute(
            "SELECT COALESCE(SUM(quantity), 0) q "
            "FROM consignment_return_lines WHERE kind = 'unsold'"
        ).fetchone()["q"]
    finally:
        conn.close()
    assert booked_corrections == st["corrected"]
    assert booked_returns == st["unsold_returns"]


# ---------------------------------------------------------------------------
# Persistence across restart
# ---------------------------------------------------------------------------


def test_state_survives_a_new_connection_and_replay_after_restart(client):
    iid = stock_issue(client, {"B1": 5})
    consignment_order(client, iid, order_no="CO-1", qty=5, price=100)
    ship(client, "CO-1")
    sale_payload = {
        "sale_no": "SL-1",
        "order_no": "CO-1",
        "lines": [{"issue_id": iid, "batch_no": "B1", "quantity": 3}],
    }
    client.post("/api/consignment/sales", json=sale_payload)

    # Simulate a service restart: brand new connections/process state, same
    # SQLite file.  Replays must not double-post and bills must be intact.
    conn = connect()
    try:
        rep, replayed = csvc.record_sale(
            conn,
            "SL-1",
            order_no="CO-1",
            raw_lines=[
                {"issue_id": iid, "batch_no": "B1", "quantity": 3}
            ],
        )
        assert replayed is True and rep["total_units"] == 3
        bill, replayed_bill, created = csvc.create_settlement(conn, "ST-1", "ST-1")
        assert created is True and replayed_bill is False
        assert bill["total_amount_cents"] == 300
    finally:
        conn.close()

    # Retrying the settlement after "restart" returns the same immutable bill.
    conn = connect()
    try:
        bill2, replayed_bill, created = csvc.create_settlement(conn, "ST-1", "ST-1")
        assert replayed_bill is True and created is False
        assert bill2["settlement_no"] == "ST-1"
        assert bill2["total_amount_cents"] == 300
    finally:
        conn.close()
