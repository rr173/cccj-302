"""Behavior + concurrency tests for replenishment orders and inventory.

Includes real-HTTP mock-carrier integration tests (in-process thread) for
the confirmed-but-response-dropped -> restart-free reconciliation path.
"""

from __future__ import annotations

import os
import tempfile
import threading
import uuid
from pathlib import Path

import pytest

# Isolated database before importing the application.
_TMP_DIR = tempfile.TemporaryDirectory(prefix="orders-tests-")
os.environ["RULES_DB"] = str(Path(_TMP_DIR.name) / "orders.db")
os.environ["CARRIER_MODE"] = "embedded"
os.environ.pop("CARRIER_BASE_URL", None)

from fastapi.testclient import TestClient  # noqa: E402

from app import orders_service as svc  # noqa: E402
from app.carrier_client import CarrierOutcome  # noqa: E402
from app.database import connect, init_db  # noqa: E402
from app.main import app  # noqa: E402

init_db(seed_demo=True)


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def clean_order_tables():
    # Carrier mode defaults are set at module import; the http_carrier
    # fixture overrides them with its own monkeypatch when needed.
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM return_lines")
        conn.execute("DELETE FROM returns")
        # Consignment tables reference orders/issues; clear them before the
        # core order tables so the foreign-key constraints stay satisfied when
        # test modules share one RULES_DB file.
        conn.execute("DELETE FROM consignment_settlement_entries")
        conn.execute("DELETE FROM consignment_settlements")
        conn.execute("DELETE FROM consignment_return_lines")
        conn.execute("DELETE FROM consignment_returns")
        conn.execute("DELETE FROM consignment_correction_lines")
        conn.execute("DELETE FROM consignment_corrections")
        conn.execute("DELETE FROM consignment_sale_lines")
        conn.execute("DELETE FROM consignment_sales")
        conn.execute("DELETE FROM consignment_prices")
        conn.execute("DELETE FROM consignment_orders")
        conn.execute("DELETE FROM shipments")
        conn.execute("DELETE FROM shipment_allocations")
        conn.execute("DELETE FROM recalls")
        conn.execute("DELETE FROM issue_batches")
        conn.execute("DELETE FROM stock_movements")
        conn.execute("DELETE FROM order_lines")
        conn.execute("DELETE FROM replenishment_orders")
        conn.execute("DELETE FROM carrier_decisions")
        conn.execute("DELETE FROM issues")
        # Publications created by these tests are left for FK simplicity but
        # every test uses unique ids.
        conn.execute("COMMIT")
    finally:
        conn.close()
    yield


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def new_publication(client: TestClient, region_choice: dict | None = None) -> str:
    pid = "pub" + uuid.uuid4().hex[:12]
    body = {"id": pid, "name": "刊物 " + pid}
    if region_choice:
        body["choices"] = region_choice
    r = client.post("/api/v2/publications", json=body)
    assert r.status_code == 201, r.text
    return pid


def new_issue(
    client: TestClient,
    stock: int = 0,
    publication_id: str | None = None,
    issue_id: str | None = None,
) -> str:
    publication_id = publication_id or new_publication(client, {"CN": "allow", "EU": "allow"})
    issue_id = issue_id or ("iss" + uuid.uuid4().hex[:12])
    r = client.post(
        "/api/issues",
        json={"id": issue_id, "publication_id": publication_id, "label": "第1期"},
    )
    assert r.status_code == 201, r.text
    if stock:
        r = client.post(f"/api/issues/{issue_id}/stock-in", json={"amount": stock})
        assert r.status_code == 200, r.text
    return issue_id


def place_order(
    client: TestClient,
    order_no: str | None = None,
    region: str = "CN",
    lines: list | None = None,
    expected: int = 201,
):
    order_no = order_no or ("ORD" + uuid.uuid4().hex[:10].upper())
    lines = lines or []
    r = client.post(
        "/api/orders",
        json={"order_no": order_no, "region_code": region, "lines": lines},
    )
    assert r.status_code == expected, r.text
    return order_no, r


def issue_counts(client: TestClient, issue_id: str) -> dict:
    body = client.get(f"/api/issues/{issue_id}").json()
    return {k: body[k] for k in ("total", "available", "reserved", "shipped")}


# ---------------------------------------------------------------------------
# Catalog / stock
# ---------------------------------------------------------------------------


def test_create_issue_and_stock_in_counts(client):
    pid = new_publication(client)
    iid = "I-" + uuid.uuid4().hex[:8]
    r = client.post(
        "/api/warehouse/issues",
        json={"issue_id": iid, "publication_id": pid, "label": "2026 春季号"},
    )
    assert r.status_code == 201
    assert r.json()["available"] == 0

    r = client.post(f"/api/warehouse/issues/{iid}/stock-in", json={"quantity": 8})
    assert r.status_code == 200
    assert issue_counts(client, iid) == {
        "total": 8,
        "available": 8,
        "reserved": 0,
        "shipped": 0,
    }

    # Alias endpoint + qty spelling
    r = client.post(f"/api/issues/{iid}/replenish", json={"qty": 2})
    assert r.status_code == 200
    assert client.get(f"/api/issues/{iid}").json()["total"] == 10


def test_stock_in_rejects_non_positive(client):
    iid = new_issue(client, stock=1)
    for bad in (0, -3, "abc", True):
        r = client.post(f"/api/issues/{iid}/stock-in", json={"amount": bad})
        assert r.status_code == 422, bad


def test_stock_in_idempotency_key_replays(client):
    iid = new_issue(client, stock=0)
    headers = {"Idempotency-Key": "stock-event-1"}
    r1 = client.post(f"/api/issues/{iid}/stock-in", json={"amount": 5}, headers=headers)
    r2 = client.post(f"/api/issues/{iid}/stock-in", json={"amount": 5}, headers=headers)
    assert r1.status_code == 200 and r2.status_code == 200
    assert r2.json()["replayed"] is True
    assert client.get(f"/api/issues/{iid}").json()["total"] == 5


# ---------------------------------------------------------------------------
# Order placement / idempotency / whole-order acceptance
# ---------------------------------------------------------------------------


def test_order_reserves_stock_and_replays(client):
    iid = new_issue(client, stock=10)
    no = "ORD-IDEM-1"
    line = [{"issue_id": iid, "quantity": 3}]
    no, r1 = place_order(client, no, lines=line)
    assert r1.json()["status"] == "reserved"
    assert r1.status_code == 201

    r2 = client.post(
        "/api/replenishment-orders",
        json={"order_id": no, "region": "CN", "items": [{"issue": iid, "qty": 3}]},
    )
    assert r2.status_code == 200
    assert r2.headers["X-Idempotent-Replay"] == "true"
    assert r2.json()["order_no"] == no
    # Replay body is exactly the original order representation.
    assert r1.json() == r2.json()
    assert issue_counts(client, iid)["reserved"] == 3


def test_same_order_no_different_content_conflicts(client):
    iid = new_issue(client, stock=10)
    no = "ORD-CONFLICT-1"
    place_order(client, no, lines=[{"issue_id": iid, "quantity": 1}])
    r = client.post(
        "/api/orders",
        json={"order_no": no, "region_code": "CN", "lines": [{"issue_id": iid, "quantity": 2}]},
    )
    assert r.status_code == 409
    assert r.json()["error"] == "order_content_conflict"
    # Original reservation untouched
    assert issue_counts(client, iid)["reserved"] == 1


def test_duplicate_issue_lines_rejected(client):
    iid = new_issue(client, stock=10)
    r = client.post(
        "/api/orders",
        json={
            "order_no": "ORD-DUP-LINES",
            "region_code": "CN",
            "lines": [
                {"issue_id": iid, "quantity": 1},
                {"issue_id": iid, "quantity": 2},
            ],
        },
    )
    assert r.status_code == 422
    assert r.json()["error"] == "duplicate_issue_line"


@pytest.mark.parametrize("qty", [0, -1, "x", 1.5])
def test_quantity_must_be_positive_int(client, qty):
    iid = new_issue(client, stock=10)
    r = client.post(
        "/api/orders",
        json={
            "order_no": "ORD-BAD-Q",
            "region_code": "CN",
            "lines": [{"issue_id": iid, "quantity": qty}],
        },
    )
    assert r.status_code == 422


def test_insufficient_stock_rejects_whole_order(client):
    i1 = new_issue(client, stock=2)
    i2 = new_issue(client, stock=1)
    no = "ORD-SHORT"
    _, r = place_order(
        client,
        no,
        lines=[
            {"issue_id": i1, "quantity": 2},
            {"issue_id": i2, "quantity": 2},
        ],
        expected=409,
    )
    assert r.json()["error"] == "order_not_acceptable"
    assert r.json()["details"]["stock"][0]["issue_id"] == i2
    # Nothing reserved
    assert issue_counts(client, i1)["reserved"] == 0
    assert issue_counts(client, i2)["reserved"] == 0
    assert client.get(f"/api/orders/{no}").status_code == 404


def test_stock_is_shared_across_regions(client):
    iid = new_issue(client, stock=4)
    place_order(client, region="CN", lines=[{"issue_id": iid, "quantity": 3}])
    # EU is also allowed by default seed for the new publication choices
    no2, r2 = place_order(
        client, region="EU", lines=[{"issue_id": iid, "quantity": 2}], expected=409
    )
    assert r2.json()["details"]["stock"][0]["available"] == 1
    place_order(client, region="EU", lines=[{"issue_id": iid, "quantity": 1}])
    counts = issue_counts(client, iid)
    assert counts["available"] == 0 and counts["reserved"] == 4


def test_order_checks_current_distribution_rule(client):
    # New publication inherits group default for US=false
    pid = new_publication(client)
    iid = new_issue(client, stock=5, publication_id=pid)
    _, r = place_order(
        client, region="US", lines=[{"issue_id": iid, "quantity": 1}], expected=409
    )
    assert "distribution_not_allowed" in r.json()["details"]["reasons"]
    assert issue_counts(client, iid)["reserved"] == 0

    client.patch(f"/api/v2/publications/{pid}", json={"choices": {"US": "allow"}})
    place_order(client, region="US", lines=[{"issue_id": iid, "quantity": 1}])
    assert issue_counts(client, iid)["reserved"] == 1


# ---------------------------------------------------------------------------
# Ship / cancel state machine (embedded carrier)
# ---------------------------------------------------------------------------


def test_ship_converts_reservation_to_shipped_with_waybill(client):
    iid = new_issue(client, stock=10)
    no, _ = place_order(client, lines=[{"issue_id": iid, "quantity": 4}])
    r = client.post(f"/api/orders/{no}/ship")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "shipped"
    assert body["waybill_no"]
    assert body["waybill_no"] == body["carrier"]["waybill_no"]

    counts = issue_counts(client, iid)
    assert counts == {"total": 10, "available": 6, "reserved": 0, "shipped": 4}

    # Repeated ship is idempotent: same waybill, no double movement.
    r2 = client.post(f"/api/orders/{no}/ship")
    assert r2.status_code == 200
    assert r2.json()["waybill_no"] == body["waybill_no"]
    assert issue_counts(client, iid)["shipped"] == 4


def test_ship_recheck_blocks_on_stop_and_keeps_reservation(client):
    pid = new_publication(client, {"CN": "allow"})
    iid = new_issue(client, stock=6, publication_id=pid)
    no, _ = place_order(client, region="CN", lines=[{"issue_id": iid, "quantity": 2}])

    client.patch(f"/api/v2/publications/{pid}", json={"choices": {"CN": "stop"}})
    r = client.post(f"/api/orders/{no}/ship")
    assert r.status_code == 409
    assert r.json()["error"] == "ship_blocked_by_rules"
    order = client.get(f"/api/orders/{no}").json()
    assert order["status"] == "reserved"
    assert order["carrier_state"] == "idle"
    assert order["blocked"]["allowed"] is False
    counts = issue_counts(client, iid)
    assert counts["reserved"] == 2 and counts["shipped"] == 0

    # Re-allow -> ship now goes through.
    client.patch(f"/api/v2/publications/{pid}", json={"choices": {"CN": "allow"}})
    r = client.post(f"/api/orders/{no}/ship")
    assert r.status_code == 200
    assert r.json()["status"] == "shipped"


def test_stop_after_acceptance_does_not_rejudge(client, monkeypatch):
    iid = new_issue(client, stock=3)
    no, _ = place_order(client, lines=[{"issue_id": iid, "quantity": 1}])

    class FlakyThenDecision:
        def __init__(self):
            self.calls = 0

        def ship(self, order_no):
            self.calls += 1
            if self.calls == 1:
                return CarrierOutcome(kind="unreachable", error="boom")
            return CarrierOutcome(
                kind="shipped", decision="shipped", waybill_no="WB-FAKE-1"
            )

        def cancel(self, order_no):
            return CarrierOutcome(kind="unknown", http_status=404)

        def query(self, order_no):
            return CarrierOutcome(
                kind="shipped", decision="shipped", waybill_no="WB-FAKE-1"
            )

    fake = FlakyThenDecision()
    monkeypatch.setattr(svc, "get_gateway", lambda: fake)

    # First ship: rule check passes -> accepted, carrier call "lost".
    r = client.post(f"/api/orders/{no}/ship")
    assert r.status_code == 202
    assert r.json()["status"] == "accepted"

    # Rule is stopped AFTER acceptance; recovery must not re-check rules.
    pid = client.get(f"/api/issues/{iid}").json()["publication_id"]
    client.patch(f"/api/v2/publications/{pid}", json={"choices": {"CN": "stop"}})

    r = client.post(f"/api/orders/{no}/recover")
    assert r.status_code == 200
    assert r.json()["status"] == "shipped"
    assert r.json()["waybill_no"] == "WB-FAKE-1"
    counts = issue_counts(client, iid)
    assert counts["shipped"] == 1 and counts["reserved"] == 0


def test_direct_cancel_before_acceptance_releases(client):
    iid = new_issue(client, stock=5)
    no, _ = place_order(client, lines=[{"issue_id": iid, "quantity": 2}])
    r = client.post(f"/api/orders/{no}/cancel")
    assert r.status_code == 200
    assert r.json()["status"] == "canceled"
    assert r.json()["cancel_kind"] == "direct"
    assert r.json()["ship_accepted"] is False
    assert r.json()["accepted"] is False
    counts = issue_counts(client, iid)
    assert counts["available"] == 5 and counts["reserved"] == 0

    # Replay cancel returns same order, no extra movement.
    r2 = client.post(f"/api/orders/{no}/cancel")
    assert r2.status_code == 200
    assert issue_counts(client, iid)["available"] == 5


def test_cancel_after_locally_shipped_is_conflict(client):
    iid = new_issue(client, stock=5)
    no, _ = place_order(client, lines=[{"issue_id": iid, "quantity": 1}])
    client.post(f"/api/orders/{no}/ship")
    r = client.post(f"/api/orders/{no}/cancel")
    assert r.status_code == 409
    assert r.json()["error"] == "order_already_shipped"


def test_carrier_adjudicated_cancel_releases_stock(client, monkeypatch):
    iid = new_issue(client, stock=6)
    no, _ = place_order(client, lines=[{"issue_id": iid, "quantity": 2}])

    class CancelWins:
        def cancel(self, order_no):
            return CarrierOutcome(kind="unreachable", error="response dropped")

        def ship(self, order_no):
            return CarrierOutcome(kind="unknown", http_status=404)

        def query(self, order_no):
            # Carrier actually confirmed cancellation before response loss.
            return CarrierOutcome(kind="canceled", decision="canceled")

    fake = CancelWins()
    monkeypatch.setattr(svc, "get_gateway", lambda: fake)

    # Accept shipment first with an unreachable ship outcome.
    r = client.post(f"/api/orders/{no}/ship")
    assert r.status_code == 202
    # Cancel attempt also loses its response -> still pending, stock held.
    r = client.post(f"/api/orders/{no}/cancel")
    assert r.status_code == 202
    assert issue_counts(client, iid)["reserved"] == 2

    r = client.post(f"/api/orders/{no}/recover")
    assert r.json()["status"] == "canceled"
    assert r.json()["recovery"]["changed"] is True
    body = client.get(f"/api/orders/{no}").json()
    assert body["cancel_kind"] == "carrier"
    counts = issue_counts(client, iid)
    assert counts["available"] == 6 and counts["reserved"] == 0 and counts["shipped"] == 0


def test_timeout_or_empty_query_is_not_cancellation(client, monkeypatch):
    iid = new_issue(client, stock=6)
    no, _ = place_order(client, lines=[{"issue_id": iid, "quantity": 1}])

    class NeverKnow:
        def ship(self, order_no):
            return CarrierOutcome(kind="unreachable", error="timeout")

        def cancel(self, order_no):
            return CarrierOutcome(kind="unreachable", error="timeout")

        def query(self, order_no):
            return CarrierOutcome(kind="unreachable", error="timeout")

    monkeypatch.setattr(svc, "get_gateway", lambda: NeverKnow())
    r = client.post(f"/api/orders/{no}/ship")
    assert r.status_code == 202
    r = client.post("/api/admin/recover")
    assert r.json()["finalized_count"] == 0
    assert r.json()["pending_count"] == 1
    order = client.get(f"/api/orders/{no}").json()
    assert order["status"] == "accepted"
    assert issue_counts(client, iid)["reserved"] == 1


# ---------------------------------------------------------------------------
# Concurrency / exactly-once accounting
# ---------------------------------------------------------------------------


def test_concurrent_oversell_exactly_one_winner(client):
    iid = new_issue(client, stock=1)
    n = 10
    barrier = threading.Barrier(n)
    results: list[int] = []
    lock = threading.Lock()

    def worker(idx):
        conn = connect()
        try:
            barrier.wait()
            try:
                _, created = svc.create_order(
                    conn,
                    f"RACE-SELL-{idx}",
                    "CN",
                    [{"issue_id": iid, "quantity": 1}],
                )
                with lock:
                    results.append(201 if created else 200)
            except svc.OrderError as exc:
                with lock:
                    results.append(exc.status_code)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count(201) == 1, results
    assert results.count(409) == n - 1, results
    counts = issue_counts(client, iid)
    assert counts["available"] == 0 and counts["reserved"] == 1


def test_concurrent_identical_order_submits_reserve_once(client):
    iid = new_issue(client, stock=10)
    n = 8
    barrier = threading.Barrier(n)
    created_flags: list[bool] = []
    lock = threading.Lock()

    def worker():
        conn = connect()
        try:
            barrier.wait()
            rep, created = svc.create_order(
                conn, "RACE-IDEM", "CN", [{"issue_id": iid, "quantity": 2}]
            )
            with lock:
                created_flags.append(created)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert created_flags.count(True) == 1
    assert len(created_flags) == n
    assert issue_counts(client, iid)["reserved"] == 2
    conn = connect()
    try:
        assert conn.execute(
            "SELECT COUNT(*) c FROM replenishment_orders WHERE order_no='RACE-IDEM'"
        ).fetchone()["c"] == 1
    finally:
        conn.close()


def test_concurrent_ship_and_cancel_books_never_half(client):
    rounds = 10
    for rnd in range(rounds):
        iid = new_issue(client, stock=5)
        no = f"RACE-SC-{rnd}"
        place_order(client, no, lines=[{"issue_id": iid, "quantity": 3}])

        n = 8
        barrier = threading.Barrier(n)

        def ship_worker():
            conn = connect()
            try:
                barrier.wait()
                try:
                    svc.request_shipment(conn, no)
                except svc.OrderError:
                    pass
            finally:
                conn.close()

        def cancel_worker():
            conn = connect()
            try:
                barrier.wait()
                try:
                    svc.request_cancellation(conn, no)
                except svc.OrderError:
                    pass
            finally:
                conn.close()

        threads = []
        for i in range(n):
            target = ship_worker if i % 2 == 0 else cancel_worker
            threads.append(threading.Thread(target=target))
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        order = client.get(f"/api/orders/{no}").json()
        counts = issue_counts(client, iid)
        assert counts["reserved"] == 0, (rnd, order["status"], counts)
        assert counts["total"] == 5

        conn = connect()
        try:
            ship_moves = conn.execute(
                "SELECT COUNT(*) c FROM stock_movements "
                "WHERE idem_key = ?",
                (f"{no}:ship:{iid}",),
            ).fetchone()["c"]
            cancel_moves = conn.execute(
                "SELECT COUNT(*) c FROM stock_movements "
                "WHERE idem_key IN (?, ?)",
                (f"{no}:direct_cancel:{iid}", f"{no}:carrier_cancel:{iid}"),
            ).fetchone()["c"]
            reserve_moves = conn.execute(
                "SELECT COUNT(*) c FROM stock_movements WHERE idem_key = ?",
                (f"{no}:reserve:{iid}",),
            ).fetchone()["c"]
        finally:
            conn.close()

        assert reserve_moves == 1
        if order["status"] == "shipped":
            assert counts["shipped"] == 3 and counts["available"] == 2
            assert order["waybill_no"]
            assert ship_moves == 1 and cancel_moves == 0
        else:
            assert order["status"] == "canceled"
            assert counts["shipped"] == 0 and counts["available"] == 5
            assert ship_moves == 0 and cancel_moves == 1


# ---------------------------------------------------------------------------
# Real HTTP mock carrier integration (in-process server thread)
# ---------------------------------------------------------------------------


@pytest.fixture
def http_carrier(monkeypatch, tmp_path):
    import carrier_server

    db = tmp_path / "carrier.db"
    httpd = carrier_server.build_server(db, host="127.0.0.1", port=0)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("CARRIER_BASE_URL", f"http://127.0.0.1:{port}")
    monkeypatch.delenv("CARRIER_MODE", raising=False)
    yield {
        "base_url": f"http://127.0.0.1:{port}",
        "httpd": httpd,
        "arm_drop": httpd.arm_drop,
    }
    httpd.shutdown()
    httpd.server_close()


def test_http_carrier_happy_path_and_late_competing_op(client, http_carrier):
    import urllib.request

    iid = new_issue(client, stock=4)
    no, _ = place_order(client, lines=[{"issue_id": iid, "quantity": 1}])
    r = client.post(f"/api/orders/{no}/ship")
    assert r.status_code == 200, r.text
    wb = r.json()["waybill_no"]
    assert wb

    # A late cancel directly at the carrier gets 409 + the same shipment.
    import json
    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        http_carrier["base_url"] + "/carrier/cancellations",
        data=json.dumps({"order_no": no}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=5)
    body = json.loads(exc.value.read())
    assert exc.value.code == 409
    assert body["status"] == "shipped"
    assert body["waybill_no"] == wb


def test_http_carrier_first_decision_wins_under_race(http_carrier):
    import concurrent.futures
    import json
    import urllib.error
    import urllib.request

    base = http_carrier["base_url"]

    def op(kind):
        req = urllib.request.Request(
            f"{base}/{kind}",
            data=json.dumps({"order_no": "CARRIER-RACE"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    kinds = ["carrier/shipments"] * 10 + ["carrier/cancellations"] * 10
    with concurrent.futures.ThreadPoolExecutor(20) as pool:
        results = list(pool.map(op, kinds))

    decisions = {payload["status"] for _, payload in results}
    assert len(decisions) == 1, decisions
    final = decisions.pop()
    waybills = {p.get("waybill_no") for _, p in results if p.get("waybill_no")}
    if final == "shipped":
        assert len(waybills) == 1
    # Exactly one first committer gets 200; the rest see 409 replay/conflict.
    assert sum(1 for code, _ in results if code == 200) == 1


def test_http_response_drop_concurrent_recovery_once(client, http_carrier):
    iid = new_issue(client, stock=8)
    no, _ = place_order(client, lines=[{"issue_id": iid, "quantity": 3}])

    # Carrier will commit + confirm but drop the very first ship response.
    http_carrier["arm_drop"]("ship", 1)
    r = client.post(f"/api/orders/{no}/ship")
    assert r.status_code == 202
    assert r.json()["status"] == "accepted"
    # Reservation still held while outcome is uncertain.
    assert issue_counts(client, iid)["reserved"] == 3

    # Hammer recovery concurrently: exactly one transition + one movement.
    n = 6
    barrier = threading.Barrier(n)
    changed: list[bool] = []
    lock = threading.Lock()

    def recover_worker():
        conn = connect()
        try:
            barrier.wait()
            result = svc.recover_one(conn, no)
            with lock:
                changed.append(bool(result["changed"]))
        finally:
            conn.close()

    threads = [threading.Thread(target=recover_worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert changed.count(True) == 1, changed
    order = client.get(f"/api/orders/{no}").json()
    assert order["status"] == "shipped"
    assert order["waybill_no"]
    counts = issue_counts(client, iid)
    assert counts == {"total": 8, "available": 5, "reserved": 0, "shipped": 3}

    # A second recovery is a no-op and the waybill stays unique/stable.
    again = client.post("/api/admin/recover").json()
    assert again["finalized_count"] == 0
    assert client.get(f"/api/orders/{no}").json()["waybill_no"] == order["waybill_no"]

    conn = connect()
    try:
        assert conn.execute(
            "SELECT COUNT(*) c FROM stock_movements WHERE idem_key = ?",
            (f"{no}:ship:{iid}",),
        ).fetchone()["c"] == 1
        assert conn.execute(
            "SELECT COUNT(DISTINCT waybill_no) c FROM replenishment_orders "
            "WHERE order_no = ?",
            (no,),
        ).fetchone()["c"] == 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Print-batch recalls (召回)
# ---------------------------------------------------------------------------


def stock_batch(client, issue_id: str, batch_no: str, amount: int) -> None:
    r = client.post(
        f"/api/issues/{issue_id}/stock-in",
        json={"amount": amount, "batch_no": batch_no},
    )
    assert r.status_code == 200, r.text


def recall(client, issue_id: str, batch_no: str, expected: int = 201):
    r = client.post(
        "/api/recalls",
        json={"issue_id": issue_id, "batch_no": batch_no, "reason": "印错"},
    )
    assert r.status_code == expected, r.text
    return r


def full_issue(client, issue_id: str) -> dict:
    body = client.get(f"/api/issues/{issue_id}").json()
    return {k: body[k] for k in ("total", "available", "reserved", "shipped", "quarantined")}


def test_batch_stock_in_and_recall_quarantines_unsold_copies(client):
    pid = new_publication(client, {"CN": "allow"})
    iid = new_issue(client, publication_id=pid, issue_id="RC-BATCH-1")
    stock_batch(client, iid, "B1", 5)
    stock_batch(client, iid, "B2", 5)
    # Legacy stock-in without batch number stays unbatched and usable.
    r = client.post(f"/api/issues/{iid}/stock-in", json={"amount": 2})
    assert r.status_code == 200

    batches = client.get(f"/api/issues/{iid}/batches").json()["batches"]
    by_batch = {b["batch_no"]: b["total"] for b in batches}
    assert by_batch == {None: 2, "B1": 5, "B2": 5}

    # Recall B1: its 5 unsold copies are isolated immediately.
    rep = recall(client, iid, "B1").json()
    assert rep["batch_no"] == "B1"
    assert rep["quarantined_units"] == 5
    counts = full_issue(client, iid)
    assert counts == {
        "total": 12,
        "available": 7,
        "reserved": 0,
        "shipped": 0,
        "quarantined": 5,
    }
    # Another batch of the same issue can still be ordered.
    no, r = place_order(client, lines=[{"issue_id": iid, "quantity": 4}])
    assert full_issue(client, iid)["available"] == 3
    assert client.get(f"/api/orders/{no}").json()["status"] == "reserved"

    # Repeating the same recall returns the same recall, no extra quarantine.
    again = recall(client, iid, "B1", expected=200).json()
    assert again["recall_id"] == rep["recall_id"]
    assert full_issue(client, iid)["quarantined"] == 5
    assert client.get("/api/recalls").json()["count"] == 1


def test_recall_unknown_batch_and_unbatched_are_rejected(client):
    iid = new_issue(client, stock=3)
    r = client.post("/api/recalls", json={"issue_id": iid, "batch_no": "NOPE"})
    assert r.status_code == 422 and r.json()["error"] == "unknown_batch"
    r = client.post("/api/recalls", json={"issue_id": iid})
    assert r.status_code == 422 and r.json()["error"] == "invalid_batch_no"


def test_reserved_order_completes_from_healthy_batch_after_recall(client):
    iid = new_issue(client, publication_id=new_publication(client, {"CN": "allow"}))
    stock_batch(client, iid, "B1", 5)
    stock_batch(client, iid, "B2", 5)
    no, _ = place_order(client, lines=[{"issue_id": iid, "quantity": 4}])

    recall(client, iid, "B1")
    # Order is not canceled; its reservation is retained.
    order = client.get(f"/api/orders/{no}").json()
    assert order["status"] == "reserved"
    assert full_issue(client, iid)["reserved"] == 4

    # B2 alone covers the whole order, so shipment still goes through and
    # the packing uses only the healthy batch.
    r = client.post(f"/api/orders/{no}/ship")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "shipped"
    assert body["lines"][0]["batches"] == [
        {
            "batch_no": "B2",
            "quantity": 4,
            "recalled": False,
            "shipped": 4,
            "returned": 0,
        }
    ]
    assert full_issue(client, iid) == {
        "total": 10,
        "available": 1,
        "reserved": 0,
        "shipped": 4,
        "quarantined": 5,
    }


def test_reserved_order_blocked_when_recall_leaves_too_little(client):
    iid = new_issue(client, publication_id=new_publication(client, {"CN": "allow"}))
    stock_batch(client, iid, "B1", 5)
    no, _ = place_order(client, lines=[{"issue_id": iid, "quantity": 4}])
    recall(client, iid, "B1")

    r = client.post(f"/api/orders/{no}/ship")
    assert r.status_code == 409
    assert r.json()["error"] == "ship_blocked_by_recall"
    order = client.get(f"/api/orders/{no}").json()
    assert order["status"] == "reserved" and order["carrier_state"] == "idle"
    assert full_issue(client, iid)["reserved"] == 4

    # The reservation can still be canceled explicitly.
    r = client.post(f"/api/orders/{no}/cancel")
    assert r.status_code == 200 and r.json()["cancel_kind"] == "direct"
    assert full_issue(client, iid)["reserved"] == 0

    # The isolated copies are never orderable, even though "total" is larger.
    r = client.post(
        "/api/orders",
        json={"order_no": "RC-AFTER-CANCEL", "region_code": "CN",
              "lines": [{"issue_id": iid, "quantity": 1}]},
    )
    assert r.status_code == 409


def test_accepted_unknown_outcome_is_not_shipped_and_recall_waits(client, monkeypatch):
    pid = new_publication(client, {"CN": "allow"})
    iid = new_issue(client, publication_id=pid)
    stock_batch(client, iid, "B1", 5)
    stock_batch(client, iid, "B2", 5)
    no = "RC-PENDING"
    place_order(client, no, lines=[{"issue_id": iid, "quantity": 3}])

    class Unknown:
        def ship(self, order_no):
            return CarrierOutcome(kind="unreachable", error="response dropped")

        def cancel(self, order_no):
            return CarrierOutcome(kind="unknown", http_status=404)

        def query(self, order_no):
            return CarrierOutcome(kind="unreachable", error="timeout")

    fake = Unknown()
    monkeypatch.setattr(svc, "get_gateway", lambda: fake)
    r = client.post(f"/api/orders/{no}/ship")
    assert r.status_code == 202 and r.json()["status"] == "accepted"
    # Frozen packing decided at first acceptance (B1 is oldest).
    order = client.get(f"/api/orders/{no}").json()
    assert order["lines"][0]["batches"][0]["batch_no"] == "B1"
    assert order["waybill_no"] is None

    rep = recall(client, iid, "B1").json()
    # Copies already locked into an accepted shipment are not quarantined
    # twice; only the unsold remainder is isolated.
    assert rep["quarantined_units"] == 2
    assert rep["affected_pending_orders"] == [
        {
            "order_no": no,
            "region_code": "CN",
            "status": "accepted",
            "quantity": 3,
            "carrier_result": "undetermined",
            "recalled_units": 3,
        }
    ]
    assert rep["shipped_waybills"] == []

    # Unknown carrier outcome must not be reported as shipped/available.
    order = client.get(f"/api/orders/{no}").json()
    assert order["status"] == "accepted"
    assert order["waybill_no"] is None
    assert full_issue(client, iid)["shipped"] == 0
    assert full_issue(client, iid)["available"] == 5

    # The packing cannot be rewritten by retrying ship.
    r = client.post(f"/api/orders/{no}/ship")
    assert r.status_code == 202
    order = client.get(f"/api/orders/{no}").json()
    assert order["lines"][0]["batches"] == [
        {
            "batch_no": "B1",
            "quantity": 3,
            "recalled": True,
            "shipped": 0,
            "returned": 0,
        }
    ]

    class Confirmed:
        def ship(self, order_no):
            return CarrierOutcome(
                kind="shipped", decision="shipped", waybill_no="WB-RC-1"
            )

        def cancel(self, order_no):
            return CarrierOutcome(kind="unknown", http_status=404)

        def query(self, order_no):
            return CarrierOutcome(
                kind="shipped", decision="shipped", waybill_no="WB-RC-1"
            )

    monkeypatch.setattr(svc, "get_gateway", lambda: Confirmed())
    r = client.post(f"/api/orders/{no}/recover")
    assert r.status_code == 200 and r.json()["status"] == "shipped"

    order = client.get(f"/api/orders/{no}").json()
    assert order["waybill_no"] == "WB-RC-1"
    assert order["lines"][0]["batches"][0]["shipped"] == 3
    assert full_issue(client, iid) == {
        "total": 10,
        "available": 5,
        "reserved": 0,
        "shipped": 3,
        "quarantined": 2,
    }

    detail = client.get(f"/api/recalls/{rep['recall_id']}").json()
    assert detail["quarantined_units"] == 2
    assert detail["shipped_recalled_units"] == 3
    assert detail["returned_units"] == 0
    assert detail["outstanding_units"] == 3
    assert detail["shipped_waybills"][0]["waybill_no"] == "WB-RC-1"
    assert detail["shipped_waybills"][0]["units_to_recover"] == 3


def test_carrier_cancel_quarantines_recalled_allocation(client, monkeypatch):
    iid = new_issue(client, publication_id=new_publication(client, {"CN": "allow"}))
    stock_batch(client, iid, "B1", 5)
    stock_batch(client, iid, "B2", 5)
    no = "RC-CANCEL"
    place_order(client, no, lines=[{"issue_id": iid, "quantity": 2}])

    class Losing:
        def ship(self, order_no):
            return CarrierOutcome(kind="unreachable", error="boom")

        def cancel(self, order_no):
            return CarrierOutcome(kind="unreachable", error="boom")

        def query(self, order_no):
            return CarrierOutcome(kind="canceled", decision="canceled")

    monkeypatch.setattr(svc, "get_gateway", lambda: Losing())
    r = client.post(f"/api/orders/{no}/ship")
    assert r.status_code == 202

    rep = recall(client, iid, "B1").json()
    assert rep["quarantined_units"] == 3  # 5 unsold; 2 locked in accepted

    r = client.post(f"/api/orders/{no}/recover")
    assert r.status_code == 200
    order = client.get(f"/api/orders/{no}").json()
    assert order["status"] == "canceled" and order["cancel_kind"] == "carrier"
    # The 2 recalled copies locked in the canceled shipment now join quarantine.
    assert full_issue(client, iid) == {
        "total": 10,
        "available": 5,
        "reserved": 0,
        "shipped": 0,
        "quarantined": 5,
    }
    detail = client.get(f"/api/recalls/{rep['recall_id']}").json()
    assert detail["quarantined_units"] == 5
    assert detail["affected_pending_orders"] == []
    assert detail["shipped_waybills"] == []


def test_returns_partial_retry_conflict_and_caps(client):
    iid = new_issue(client, publication_id=new_publication(client, {"CN": "allow"}))
    stock_batch(client, iid, "B1", 5)
    stock_batch(client, iid, "B2", 5)
    no = "RC-RETURN"
    place_order(client, no, lines=[{"issue_id": iid, "quantity": 4}])
    ship = client.post(f"/api/orders/{no}/ship").json()
    waybill = ship["waybill_no"]
    rep = recall(client, iid, "B1").json()
    recall_id = rep["recall_id"]
    assert rep["quarantined_units"] == 1  # 4 shipped from B1, 1 isolated

    before = full_issue(client, iid)
    payload = {
        "return_no": "RET-1",
        "recall_id": recall_id,
        "waybill_no": waybill,
        "lines": [{"quantity": 2}],
    }
    r = client.post("/api/returns", json=payload)
    assert r.status_code == 201, r.text
    assert r.json()["total_units"] == 2

    # Same number + identical content is a replay, not a second return.
    r2 = client.post("/api/returns", json=payload)
    assert r2.status_code == 200 and r2.json()["replayed"] is True
    assert r2.json()["return_id"] == r.json()["return_id"]

    # Same number + different content conflicts.
    changed = dict(payload)
    changed["lines"] = [{"quantity": 3}]
    r3 = client.post("/api/returns", json=changed)
    assert r3.status_code == 409
    assert r3.json()["error"] == "return_content_conflict"

    # Cumulative cannot exceed the recalled units shipped on this waybill (4).
    r4 = client.post(
        "/api/returns",
        json={
            "return_no": "RET-2",
            "recall_id": recall_id,
            "order_no": no,
            "quantity": 3,
        },
    )
    assert r4.status_code == 409 and r4.json()["error"] == "return_exceeds_shipped"
    assert r4.json()["details"]["remaining"] == 2

    r5 = client.post(
        "/api/returns",
        json={
            "return_no": "RET-3",
            "recall_id": recall_id,
            "order_no": no,
            "quantity": 2,
        },
    )
    assert r5.status_code == 201

    detail = client.get(f"/api/recalls/{recall_id}").json()
    wb = detail["shipped_waybills"][0]
    assert wb["waybill_no"] == waybill
    assert wb["recalled_units"] == 4
    assert wb["returned_units"] == 4
    assert wb["outstanding_units"] == 0
    assert detail["returned_units"] == 4

    # Returns never become orderable again and never erase the shipment.
    assert full_issue(client, iid) == before
    order = client.get(f"/api/orders/{no}").json()
    assert order["status"] == "shipped" and order["waybill_no"] == waybill

    # A waybill for an unrelated (non-recalled) batch is rejected.
    r6 = client.post(
        "/api/returns",
        json={"return_no": "RET-4", "recall_id": recall_id, "order_no": "NOPE"},
    )
    assert r6.status_code == 404


def test_unbatched_legacy_stock_and_orders_are_not_guessed(client):
    # No batch numbers anywhere: old warehouses keep working.
    iid = new_issue(client, stock=4)
    assert client.get(f"/api/issues/{iid}/batches").json()["batches"][0] == {
        "batch_no": None,
        "total": 4,
        "quarantined": 0,
    }
    no = "LEGACY-ORD"
    place_order(client, no, lines=[{"issue_id": iid, "quantity": 2}])
    r = client.post(f"/api/orders/{no}/ship")
    assert r.status_code == 200
    order = client.get(f"/api/orders/{no}").json()
    assert order["lines"][0]["batches"] == [
        {
            "batch_no": None,
            "quantity": 2,
            "recalled": False,
            "shipped": 2,
            "returned": 0,
        }
    ]
    # A reserved (not accepted) order has no packing yet: never guessed.
    no2 = "LEGACY-RESERVED"
    place_order(client, no2, lines=[{"issue_id": iid, "quantity": 1}])
    assert client.get(f"/api/orders/{no2}").json()["lines"][0]["batches"] == []


def test_migrates_old_database_in_place(monkeypatch, tmp_path):
    import sqlite3 as sqlite

    old_db = tmp_path / "old.db"
    conn = sqlite.connect(old_db)
    try:
        conn.executescript(
            """
            CREATE TABLE issues (
                id TEXT PRIMARY KEY,
                publication_id TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                total_units INTEGER NOT NULL DEFAULT 0,
                reserved_units INTEGER NOT NULL DEFAULT 0,
                shipped_units INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE stock_movements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                idem_key TEXT NOT NULL UNIQUE,
                issue_id TEXT NOT NULL,
                delta_total INTEGER NOT NULL DEFAULT 0,
                delta_reserved INTEGER NOT NULL DEFAULT 0,
                delta_shipped INTEGER NOT NULL DEFAULT 0,
                reason TEXT NOT NULL,
                ref_order_no TEXT,
                created_at TEXT NOT NULL
            );
            """
        )
    finally:
        conn.close()

    monkeypatch.setenv("RULES_DB", str(old_db))
    monkeypatch.setenv("CARRIER_MODE", "embedded")
    init_db(seed_demo=True)

    conn = connect()
    try:
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(issues)")
        }
        assert "quarantined_units" in columns
        move_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(stock_movements)")
        }
        assert "batch_no" in move_cols and "delta_quarantined" in move_cols

        issue = svc.stock_in(conn, "MIG-ISSUE", 4, publication_id="demo")[0]
        assert issue["quarantined"] == 0 and issue["available"] == 4
        rep = svc.create_order(
            conn, "MIG-ORDER", "CN", [{"issue_id": "MIG-ISSUE", "quantity": 2}]
        )[0]
        assert rep["lines"][0]["batches"] == []
        shipped = svc.request_shipment(conn, "MIG-ORDER")
        assert shipped["status"] == "shipped"
        assert shipped["lines"][0]["batches"][0]["batch_no"] is None
        # Batch numbers remain usable after the in-place migration.
        svc.stock_in(conn, "MIG-ISSUE", 5, batch_no="B9")
        recall = svc.create_recall(conn, "MIG-ISSUE", "B9")[0]
        assert recall["quarantined_units"] == 5
    finally:
        conn.close()


def test_concurrent_recall_and_carrier_settlement_stay_consistent(client, monkeypatch):
    iid = new_issue(client, publication_id=new_publication(client, {"CN": "allow"}))
    stock_batch(client, iid, "B1", 5)
    stock_batch(client, iid, "B2", 5)
    no = "RC-RACE"
    place_order(client, no, lines=[{"issue_id": iid, "quantity": 3}])

    class Accepted:
        def ship(self, order_no):
            return CarrierOutcome(kind="unreachable", error="boom")

        def cancel(self, order_no):
            return CarrierOutcome(kind="unknown", http_status=404)

        def query(self, order_no):
            return CarrierOutcome(
                kind="shipped", decision="shipped", waybill_no="WB-RACE"
            )

    monkeypatch.setattr(svc, "get_gateway", lambda: Accepted())
    r = client.post(f"/api/orders/{no}/ship")
    assert r.status_code == 202

    n = 10
    barrier = threading.Barrier(n)
    recall_ids: list[int] = []
    lock = threading.Lock()

    def recall_worker():
        conn = connect()
        try:
            barrier.wait()
            rep, _ = svc.create_recall(conn, iid, "B1")
            with lock:
                recall_ids.append(rep["recall_id"])
        finally:
            conn.close()

    def settle_worker():
        conn = connect()
        try:
            barrier.wait()
            svc.recover_one(conn, no)
        finally:
            conn.close()

    threads = [
        threading.Thread(target=recall_worker if i % 2 == 0 else settle_worker)
        for i in range(n)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(set(recall_ids)) == 1, recall_ids
    counts = full_issue(client, iid)
    assert counts == {
        "total": 10,
        "available": 5,
        "reserved": 0,
        "shipped": 3,
        "quarantined": 2,
    }
    order = client.get(f"/api/orders/{no}").json()
    assert order["status"] == "shipped" and order["waybill_no"] == "WB-RACE"
    conn = connect()
    try:
        assert conn.execute(
            "SELECT COUNT(*) c FROM recalls WHERE issue_id = ? AND batch_no = 'B1'",
            (iid,),
        ).fetchone()["c"] == 1
    finally:
        conn.close()


def test_concurrent_recall_and_new_orders_never_use_recalled_stock(client):
    iid = new_issue(client, publication_id=new_publication(client, {"CN": "allow"}))
    stock_batch(client, iid, "B1", 10)
    stock_batch(client, iid, "B2", 4)
    n = 10
    barrier = threading.Barrier(n + 2)
    outcomes: list[tuple[int, str]] = []
    lock = threading.Lock()

    def order_worker(idx):
        conn = connect()
        try:
            barrier.wait()
            try:
                svc.create_order(
                    conn, f"RACE-RC-{idx}", "CN",
                    [{"issue_id": iid, "quantity": 2}],
                )
                result = (201, "ok")
            except svc.OrderError as exc:
                result = (exc.status_code, exc.code)
            with lock:
                outcomes.append(result)
        finally:
            conn.close()

    def recall_worker():
        conn = connect()
        try:
            barrier.wait()
            svc.create_recall(conn, iid, "B1")
        finally:
            conn.close()

    threads = [threading.Thread(target=order_worker, args=(i,)) for i in range(n)]
    threads += [
        threading.Thread(target=recall_worker),
        threading.Thread(target=recall_worker),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    counts = full_issue(client, iid)
    # The books must always balance: quarantined (>=0) is exactly recalled
    # unsold copies, and reserved is exactly what accepted orders reserved.
    conn = connect()
    try:
        reserved_rows = conn.execute(
            "SELECT COALESCE(SUM(ol.quantity), 0) q FROM order_lines ol "
            "JOIN replenishment_orders o ON o.order_no = ol.order_no "
            "WHERE ol.issue_id = ? AND o.status IN ('reserved', 'accepted')",
            (iid,),
        ).fetchone()["q"]
    finally:
        conn.close()
    assert counts["reserved"] == int(reserved_rows)
    assert counts["total"] == 14
    # Quarantine never exceeds the B1 batch, and every reserved copy still
    # belongs to a real order (reservations are kept, never silently dropped).
    assert counts["quarantined"] <= 10
    assert counts["available"] >= 0
    accepted = sum(1 for code, _ in outcomes if code == 201)
    assert accepted >= 2  # B1 (10) + B2 (4) cover at least a few 2-copy orders
    # Every accepted order must be completable from healthy, non-recalled stock
    # or blocked cleanly with its reservation kept; never half-shipped.
    conn = connect()
    try:
        reserved_orders = [
            row["order_no"]
            for row in conn.execute(
                "SELECT order_no FROM replenishment_orders "
                "WHERE status = 'reserved' ORDER BY order_no"
            ).fetchall()
        ]
    finally:
        conn.close()
    for order_no in reserved_orders:
        r = client.post(f"/api/orders/{order_no}/ship")
        assert r.status_code in (200, 202, 409), r.text
        if r.status_code == 409:
            assert r.json()["error"] == "ship_blocked_by_recall"
        order = client.get(f"/api/orders/{order_no}").json()
        assert order["status"] in ("shipped", "accepted", "reserved")
        if order["status"] != "reserved":
            for batch in order["lines"][0]["batches"]:
                assert batch["batch_no"] == "B2"


def test_one_line_may_ship_from_multiple_batches(client):
    iid = new_issue(client, publication_id=new_publication(client, {"CN": "allow"}))
    stock_batch(client, iid, "B1", 2)
    stock_batch(client, iid, "B2", 5)
    no = "RC-MULTI"
    place_order(client, no, lines=[{"issue_id": iid, "quantity": 6}])
    r = client.post(f"/api/orders/{no}/ship")
    assert r.status_code == 200, r.text
    batches = r.json()["lines"][0]["batches"]
    assert [(b["batch_no"], b["quantity"]) for b in batches] == [("B1", 2), ("B2", 4)]
    # Recall B1 afterwards: the shipped 2 copies are chased, nothing queued.
    rep = recall(client, iid, "B1").json()
    assert rep["quarantined_units"] == 0
    assert rep["shipped_recalled_units"] == 2
    assert rep["shipped_waybills"][0]["outstanding_units"] == 2


def test_legacy_accepted_order_without_allocation_is_not_guessed(monkeypatch, tmp_path):
    """An old DB can contain accepted/shipped orders with no batch rows."""
    import sqlite3 as sqlite

    old_db = tmp_path / "legacy_orders.db"
    conn = sqlite.connect(old_db)
    try:
        conn.executescript(
            """
            CREATE TABLE publications (
                id TEXT PRIMARY KEY, name TEXT NOT NULL,
                name_revision INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE regions (
                code TEXT PRIMARY KEY, display_name TEXT NOT NULL,
                default_allowed INTEGER NOT NULL DEFAULT 1,
                default_revision INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE issues (
                id TEXT PRIMARY KEY, publication_id TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                total_units INTEGER NOT NULL DEFAULT 0,
                reserved_units INTEGER NOT NULL DEFAULT 0,
                shipped_units INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE replenishment_orders (
                order_no TEXT PRIMARY KEY, region_code TEXT NOT NULL,
                request_hash TEXT NOT NULL, request_json TEXT NOT NULL,
                status TEXT NOT NULL, cancel_kind TEXT,
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                carrier_state TEXT NOT NULL DEFAULT 'idle',
                waybill_no TEXT, rule_check_json TEXT, last_carrier_error TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                accepted_at TEXT, finalized_at TEXT
            );
            CREATE TABLE order_lines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_no TEXT NOT NULL, issue_id TEXT NOT NULL,
                publication_id TEXT NOT NULL, quantity INTEGER NOT NULL
            );
            CREATE TABLE stock_movements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                idem_key TEXT NOT NULL UNIQUE, issue_id TEXT NOT NULL,
                delta_total INTEGER NOT NULL DEFAULT 0,
                delta_reserved INTEGER NOT NULL DEFAULT 0,
                delta_shipped INTEGER NOT NULL DEFAULT 0,
                reason TEXT NOT NULL, ref_order_no TEXT,
                created_at TEXT NOT NULL
            );
            """
        )
        ts = "2026-01-01T00:00:00+00:00"
        conn.execute(
            "INSERT INTO publications VALUES ('demo','示例周刊',1,?,?)", (ts, ts)
        )
        conn.execute(
            "INSERT INTO regions VALUES ('CN','中国区',1,1,?,?)", (ts, ts)
        )
        # 10 copies: 3 already shipped by a pre-batch order, 7 still on hand.
        conn.execute(
            "INSERT INTO issues VALUES "
            "('LEG-ISSUE','demo','旧期',10,0,3,?,?)",
            (ts, ts),
        )
        conn.execute(
            "INSERT INTO replenishment_orders VALUES "
            "('LEG-ORDER','CN','h','{}','shipped',NULL,0,'shipped','WB-OLD',"
            "NULL,NULL,?,?,?,?)",
            (ts, ts, ts, ts),
        )
        conn.execute(
            "INSERT INTO order_lines (order_no, issue_id, publication_id, quantity) "
            "VALUES ('LEG-ORDER','LEG-ISSUE','demo',3)"
        )
        conn.execute(
            "INSERT INTO stock_movements (idem_key, issue_id, delta_total, "
            "reason, created_at) VALUES ('legacy-in','LEG-ISSUE',10,"
            "'warehouse_stock_in',?)",
            (ts,),
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setenv("RULES_DB", str(old_db))
    monkeypatch.setenv("CARRIER_MODE", "embedded")
    init_db(seed_demo=True)

    conn = connect()
    try:
        # Legacy order keeps its shipped record; no batch is invented.
        legacy = svc.get_order(conn, "LEG-ORDER")
        assert legacy["status"] == "shipped" and legacy["waybill_no"] == "WB-OLD"
        assert legacy["lines"][0]["batches"] == []
        issue = svc.issue_representation(conn, "LEG-ISSUE")
        assert issue["shipped"] == 3
        # New batch stock can be recalled independently.
        svc.stock_in(conn, "LEG-ISSUE", 4, batch_no="B-NEW")
        rep = svc.create_recall(conn, "LEG-ISSUE", "B-NEW")[0]
        assert rep["quarantined_units"] == 4
        # Physical total 14 (10 legacy + 4 new batch); 3 shipped, 4 recalled
        # => 7 healthy copies orderable.  No legacy batch was guessed.
        issue = svc.issue_representation(conn, "LEG-ISSUE")
        assert issue["available"] == 7
        assert issue["uncovered_reserved_units"] == 0
        created = svc.create_order(
            conn, "NEW-ORDER", "CN", [{"issue_id": "LEG-ISSUE", "quantity": 5}]
        )[0]
        assert created["status"] == "reserved"
        # Shipping the new order uses unbatched legacy stock (never a batch).
        shipped = svc.request_shipment(conn, "NEW-ORDER")
        assert shipped["status"] == "shipped"
        assert shipped["lines"][0]["batches"] == [
            {"batch_no": None, "quantity": 5, "recalled": False,
             "shipped": 5, "returned": 0}
        ]
        # The legacy waybill is still not attributed to any batch.
        assert svc.get_order(conn, "LEG-ORDER")["lines"][0]["batches"] == []
        assert svc.issue_representation(conn, "LEG-ISSUE")["available"] == 2
    finally:
        conn.close()


def test_concurrent_returns_never_exceed_shipped_recalled_units(client):
    iid = new_issue(client, publication_id=new_publication(client, {"CN": "allow"}))
    stock_batch(client, iid, "B1", 5)
    no = "RC-RET-RACE"
    place_order(client, no, lines=[{"issue_id": iid, "quantity": 5}])
    waybill = client.post(f"/api/orders/{no}/ship").json()["waybill_no"]
    recall_id = recall(client, iid, "B1").json()["recall_id"]

    n = 10
    barrier = threading.Barrier(n)
    results: list[tuple[int, str]] = []
    lock = threading.Lock()

    def worker(idx):
        conn = connect()
        try:
            barrier.wait()
            try:
                svc.record_return(
                    conn,
                    f"RET-RACE-{idx}",
                    recall_id,
                    waybill_no=waybill,
                    quantity=1,
                )
                outcome = (201, "ok")
            except svc.OrderError as exc:
                outcome = (exc.status_code, exc.code)
            with lock:
                results.append(outcome)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    successes = sum(1 for code, _ in results if code == 201)
    assert successes == 5, results  # exactly the 5 shipped recalled copies
    detail = client.get(f"/api/recalls/{recall_id}").json()
    wb = detail["shipped_waybills"][0]
    assert wb["returned_units"] == 5
    assert wb["outstanding_units"] == 0
    assert detail["returned_units"] == 5


def test_return_requires_waybill_actually_carrying_recalled_batch(client):
    iid = new_issue(client, publication_id=new_publication(client, {"CN": "allow"}))
    stock_batch(client, iid, "B1", 3)
    stock_batch(client, iid, "B2", 3)
    recall_id = recall(client, iid, "B1").json()["recall_id"]

    # This order can only ship from the healthy B2 batch.
    no = "RC-HEALTHY-WB"
    place_order(client, no, lines=[{"issue_id": iid, "quantity": 2}])
    waybill = client.post(f"/api/orders/{no}/ship").json()["waybill_no"]

    r = client.post(
        "/api/returns",
        json={
            "return_no": "RET-HEALTHY",
            "recall_id": recall_id,
            "waybill_no": waybill,
            "quantity": 1,
        },
    )
    assert r.status_code == 409
    assert r.json()["error"] == "waybill_not_affected"
    assert client.get("/api/returns").json()["count"] == 0
