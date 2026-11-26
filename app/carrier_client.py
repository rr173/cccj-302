"""Carrier gateway.

The production-shaped adapter talks HTTP to the standalone mock carrier
(``carrier_server.py``).  When ``CARRIER_BASE_URL`` is not configured, an
embedded gateway with the same first-decision-wins semantics is used so the
service and its tests remain fully functional without an external process.

Every method returns a :class:`CarrierOutcome`; transport failures are
*values*, never exceptions, because an uncertain carrier result must leave
the order's reservation in place until explicit reconciliation.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from .database import connect, now_iso


@dataclass
class CarrierOutcome:
    # shipped | canceled | unknown (got a response, no decision) |
    # unreachable (timeout / connection drop / 5xx)
    kind: str
    http_status: int | None = None
    decision: str | None = None
    waybill_no: str | None = None
    payload: dict[str, Any] | None = None
    error: str | None = None

    @property
    def is_decision(self) -> bool:
        return self.kind in ("shipped", "canceled")


def generate_waybill_no() -> str:
    return "WB" + secrets.token_hex(8).upper()


def _outcome_from_payload(
    status_code: int, payload: dict[str, Any]
) -> CarrierOutcome:
    decision = payload.get("status") or payload.get("decision") or payload.get("state")
    waybill = (
        payload.get("waybill_no")
        or payload.get("waybill")
        or payload.get("tracking_no")
        or payload.get("tracking_number")
    )
    if decision in ("shipped", "canceled", "cancelled"):
        if decision == "cancelled":
            decision = "canceled"
        return CarrierOutcome(
            kind=decision,
            http_status=status_code,
            decision=decision,
            waybill_no=waybill,
            payload=payload,
        )
    return CarrierOutcome(
        kind="unknown",
        http_status=status_code,
        payload=payload,
        error=payload.get("error") if isinstance(payload, dict) else None,
    )


class HttpCarrierGateway:
    def __init__(self, base_url: str, timeout: float = 8.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> tuple[int | None, dict[str, Any] | None, str | None]:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                text = resp.read().decode("utf-8")
                return resp.status, (json.loads(text) if text else {}), None
        except urllib.error.HTTPError as exc:
            # 409 still carries the already-decided result.
            try:
                text = exc.read().decode("utf-8")
                payload = json.loads(text) if text else {}
            except Exception:  # pragma: no cover - defensive
                payload = None
            return exc.code, payload, None
        except Exception as exc:  # timeout, reset, dropped response, ...
            return None, None, f"{type(exc).__name__}: {exc}"

    def _post_any(
        self, paths: list[str], body: dict[str, Any]
    ) -> CarrierOutcome:
        last: CarrierOutcome | None = None
        for path in paths:
            status, payload, error = self._request("POST", path, body)
            if status is None:
                # Transport-level uncertainty (timeout / reset / dropped
                # response): the first request may already have been committed,
                # so do not spray alternate paths here. Recovery reconciles.
                return CarrierOutcome(kind="unreachable", error=error)
            if payload is not None:
                outcome = _outcome_from_payload(status, payload)
                if outcome.is_decision:
                    return outcome
                if status != 404:
                    return outcome
                last = outcome
            else:
                last = CarrierOutcome(
                    kind="unknown", http_status=status, error=f"HTTP {status}"
                )
                if status != 404:
                    return last
            # Explicit 404: this path convention is likely not implemented,
            # so trying an alias is safe.
        return last or CarrierOutcome(kind="unreachable", error="no carrier path")

    def ship(self, order_no: str) -> CarrierOutcome:
        return self._post_any(
            ["/carrier/shipments", "/ship", "/carrier/ship"],
            {"order_no": order_no},
        )

    def cancel(self, order_no: str) -> CarrierOutcome:
        return self._post_any(
            ["/carrier/cancellations", "/cancel", "/carrier/cancel"],
            {"order_no": order_no},
        )

    def query(self, order_no: str) -> CarrierOutcome:
        paths = [
            f"/carrier/orders/{order_no}",
            f"/carrier/result/{order_no}",
            f"/result/{order_no}",
            f"/orders/{order_no}",
        ]
        saw_404 = False
        for path in paths:
            status, payload, error = self._request("GET", path)
            if status == 404:
                saw_404 = True
                continue
            if payload is not None and status is not None and status < 500:
                outcome = _outcome_from_payload(status, payload)
                if outcome.is_decision:
                    return outcome
                continue
            if payload is not None and status is not None:
                return CarrierOutcome(
                    kind="unreachable", http_status=status, payload=payload, error=error
                )
            return CarrierOutcome(kind="unreachable", error=error)
        if saw_404:
            return CarrierOutcome(kind="unknown", http_status=404)
        return CarrierOutcome(kind="unreachable", error="query failed")


def embedded_decide(conn: sqlite3.Connection, order_no: str, op: str) -> CarrierOutcome:
    """First committed decision wins, exactly like the HTTP carrier."""
    ts = now_iso()
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM carrier_decisions WHERE order_no = ?", (order_no,)
        ).fetchone()
        if row is not None:
            conn.execute(
                f"UPDATE carrier_decisions SET {op}_calls = {op}_calls + 1, "
                "updated_at = ? WHERE order_no = ?",
                (ts, order_no),
            )
            conn.execute("COMMIT")
            return CarrierOutcome(
                kind=row["decision"],
                http_status=200 if row["decision"] == op else 409,
                decision=row["decision"],
                waybill_no=row["waybill_no"],
            )

        waybill = generate_waybill_no() if op == "ship" else None
        conn.execute(
            """
            INSERT INTO carrier_decisions (
                order_no, decision, waybill_no, ship_calls, cancel_calls,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_no,
                "shipped" if op == "ship" else "canceled",
                waybill,
                1 if op == "ship" else 0,
                1 if op == "cancel" else 0,
                ts,
                ts,
            ),
        )
        conn.execute("COMMIT")
        return CarrierOutcome(
            kind="shipped" if op == "ship" else "canceled",
            http_status=200,
            decision="shipped" if op == "ship" else "canceled",
            waybill_no=waybill,
        )
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


class EmbeddedCarrierGateway:
    """Same semantics/state model, persisted in the rules SQLite database."""

    def ship(self, order_no: str) -> CarrierOutcome:
        conn = connect()
        try:
            return embedded_decide(conn, order_no, "ship")
        finally:
            conn.close()

    def cancel(self, order_no: str) -> CarrierOutcome:
        conn = connect()
        try:
            return embedded_decide(conn, order_no, "cancel")
        finally:
            conn.close()

    def query(self, order_no: str) -> CarrierOutcome:
        conn = connect()
        try:
            row = conn.execute(
                "SELECT * FROM carrier_decisions WHERE order_no = ?", (order_no,)
            ).fetchone()
            if row is None:
                return CarrierOutcome(kind="unknown", http_status=404)
            return CarrierOutcome(
                kind=row["decision"],
                http_status=200,
                decision=row["decision"],
                waybill_no=row["waybill_no"],
            )
        finally:
            conn.close()


def get_gateway() -> HttpCarrierGateway | EmbeddedCarrierGateway:
    mode = os.environ.get("CARRIER_MODE", "").strip().lower()
    base_url = os.environ.get("CARRIER_BASE_URL", "").strip()
    if mode == "embedded":
        return EmbeddedCarrierGateway()
    if base_url:
        return HttpCarrierGateway(
            base_url, timeout=float(os.environ.get("CARRIER_TIMEOUT", "8"))
        )
    if mode == "http":
        return HttpCarrierGateway(
            "http://127.0.0.1:9100",
            timeout=float(os.environ.get("CARRIER_TIMEOUT", "8")),
        )
    # Zero-config default: embedded carrier so ship/cancel work in tests and
    # local exploration.  Set CARRIER_BASE_URL to use the HTTP mock carrier.
    return EmbeddedCarrierGateway()
