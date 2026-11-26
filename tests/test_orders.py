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
