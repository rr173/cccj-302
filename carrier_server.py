#!/usr/bin/env python3
"""Standalone local HTTP mock carrier with restart-safe SQLite state.

Only the Python standard library is used, so it can be copied/run anywhere::

    python3 carrier_server.py --port 9100 --db /tmp/carrier.db

Semantics
---------
* ``POST /carrier/shipments``      {"order_no": "..."}
* ``POST /carrier/cancellations``  {"order_no": "..."}
* ``GET  /carrier/orders/{order_no}``

The first operation (ship OR cancel) whose decision is committed decides the
final result for that order number.  Retries of the same operation return the
same result (and the same unique waybill for shipments); a late competing
operation receives HTTP 409 carrying the already-decided result.

Fault injection reproduces "carrier confirmed but the caller never got the
response": after the decision is committed to SQLite the process closes the
TCP connection without writing an HTTP response::

    curl -X POST http://127.0.0.1:9100/admin/faults \\
         -d '{"drop_next_ship": 1}' -H 'Content-Type: application/json'

State (decisions + waybills) lives in ``--db`` / ``$CARRIER_DB`` and survives
process restarts.  Fault counters are intentionally in-memory only.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import socket
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

SCHEMA = """
CREATE TABLE IF NOT EXISTS carrier_orders (
    order_no TEXT PRIMARY KEY,
    decision TEXT NOT NULL CHECK (decision IN ('shipped', 'canceled')),
    waybill_no TEXT UNIQUE,
    ship_calls INTEGER NOT NULL DEFAULT 0,
    cancel_calls INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def init_db(db_path: str | Path) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def new_waybill() -> str:
    return "WB" + secrets.token_hex(8).upper()


def decide(
    db_path: str | Path, order_no: str, op: str
) -> tuple[int, dict[str, Any], bool]:
    """Atomically decide or replay. Returns (http_status, payload, dropped)."""
    if not order_no or len(order_no) > 80:
        return 422, {"error": "invalid_order_no", "message": "order_no required"}, False

    conn = connect(db_path)
    try:
        ts = now_iso()
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM carrier_orders WHERE order_no = ?", (order_no,)
        ).fetchone()

        if row is not None:
            conn.execute(
                f"UPDATE carrier_orders SET {op}_calls = {op}_calls + 1, "
                "updated_at = ? WHERE order_no = ?",
                (ts, order_no),
            )
            conn.execute("COMMIT")
            decision = row["decision"]
            same = decision == op
            payload = {
                "order_no": order_no,
                "status": decision,
                "decision": decision,
                "waybill_no": row["waybill_no"],
                "replayed": True,
                "matched": same,
                "ship_calls": row["ship_calls"] + (1 if op == "ship" else 0),
                "cancel_calls": row["cancel_calls"] + (1 if op == "cancel" else 0),
                "decided_at": row["updated_at"],
            }
            if not same:
                payload["reason"] = f"already_{decision}"
                return 409, payload, False
            return 200, payload, False

        waybill = new_waybill() if op == "ship" else None
        decision = "shipped" if op == "ship" else "canceled"
        conn.execute(
            """
            INSERT INTO carrier_orders (
                order_no, decision, waybill_no, ship_calls, cancel_calls,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_no,
                decision,
                waybill,
                1 if op == "ship" else 0,
                1 if op == "cancel" else 0,
                ts,
                ts,
            ),
        )
        conn.execute("COMMIT")
        return 200, {
            "order_no": order_no,
            "status": decision,
            "decision": decision,
            "waybill_no": waybill,
            "replayed": False,
            "matched": True,
            "ship_calls": 1 if op == "ship" else 0,
            "cancel_calls": 1 if op == "cancel" else 0,
            "decided_at": ts,
        }, True
    finally:
        conn.close()


def query_order(db_path: str | Path, order_no: str) -> tuple[int, dict[str, Any]]:
    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM carrier_orders WHERE order_no = ?", (order_no,)
        ).fetchone()
        if row is None:
            return 404, {"error": "unknown_order", "order_no": order_no}
        return 200, {
            "order_no": row["order_no"],
            "status": row["decision"],
            "decision": row["decision"],
            "waybill_no": row["waybill_no"],
            "ship_calls": row["ship_calls"],
            "cancel_calls": row["cancel_calls"],
            "decided_at": row["updated_at"],
        }
    finally:
        conn.close()


class CarrierHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], db_path: str | Path) -> None:
        super().__init__(addr, CarrierHandler)
        self.db_path = str(db_path)
        self.fault_lock = threading.Lock()
        self.drop_next = {"ship": 0, "cancel": 0}

    def arm_drop(self, op: str, count: int = 1) -> None:
        with self.fault_lock:
            self.drop_next[op] = max(0, int(count))

    def consume_drop(self, op: str) -> bool:
        with self.fault_lock:
            if self.drop_next.get(op, 0) > 0:
                self.drop_next[op] -= 1
                return True
            return False


class CarrierHandler(BaseHTTPRequestHandler):
    server_version = "MockCarrier/1.0"

    # -- tiny helpers ------------------------------------------------------

    @property
    def carrier_server(self) -> CarrierHTTPServer:
        return self.server  # type: ignore[return-value]

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _drop_after_commit(self) -> None:
        """Reproduce 'confirmed at carrier, response never reached caller'."""
        self.close_connection = True
        try:
            self.connection.setsockopt(
                socket.SOL_SOCKET,
                socket.SO_LINGER,
                # l_onoff=1, l_linger=0 -> RST on close, no delivered response
                b"\x01\x00\x00\x00\x00\x00\x00\x00",
            )
        except OSError:
            pass
        try:
            self.connection.close()
        except OSError:
            pass

    def log_message(self, fmt: str, *args: Any) -> None:
        if os.environ.get("CARRIER_VERBOSE"):
            super().log_message(fmt, *args)

    # -- routing -----------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/health":
            self._send_json(200, {"status": "ok", "service": "mock-carrier"})
            return
        if path == "/admin/faults":
            srv = self.carrier_server
            with srv.fault_lock:
                faults = dict(srv.drop_next)
            self._send_json(200, {"drop_next": faults})
            return
        if path == "/admin/orders":
            conn = connect(self.carrier_server.db_path)
            try:
                rows = conn.execute(
                    "SELECT order_no, decision, waybill_no FROM carrier_orders "
                    "ORDER BY order_no"
                ).fetchall()
                self._send_json(
                    200,
                    {"orders": [dict(r) for r in rows], "count": len(rows)},
                )
            finally:
                conn.close()
            return
        for prefix in ("/carrier/orders/", "/carrier/result/", "/result/"):
            if path.startswith(prefix):
                order_no = unquote(path[len(prefix):])
                status, payload = query_order(self.carrier_server.db_path, order_no)
                self._send_json(status, payload)
                return
        self._send_json(404, {"error": "not_found", "path": path})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path.rstrip("/") or "/"
        body = self._read_json()

        if path == "/admin/faults":
            srv = self.carrier_server
            if "drop_next_ship" in body:
                srv.arm_drop("ship", int(body.get("drop_next_ship") or 0))
            if "drop_next_cancel" in body:
                srv.arm_drop("cancel", int(body.get("drop_next_cancel") or 0))
            drop_next = body.get("drop_next")
            if isinstance(drop_next, str) and drop_next in ("ship", "cancel"):
                srv.arm_drop(drop_next, int(body.get("count") or 1))
            self._send_json(200, {"armed": True})
            return

        op: str | None = None
        if path in ("/carrier/shipments", "/ship"):
            op = "ship"
        elif path in ("/carrier/cancellations", "/cancel"):
            op = "cancel"
        if op is None:
            self._send_json(404, {"error": "not_found", "path": path})
            return

        order_no = str(
            body.get("order_no") or body.get("orderNo") or body.get("order_id") or ""
        )
        status, payload, is_new = decide(self.carrier_server.db_path, order_no, op)

        # Fault applies only to the first committed decision, matching the
        # demo scenario; replays always answer so callers can recover.
        if is_new and status == 200 and self.carrier_server.consume_drop(op):
            self._drop_after_commit()
            return

        self._send_json(status, payload)


def build_server(
    db_path: str | Path, host: str = "127.0.0.1", port: int = 9100
) -> CarrierHTTPServer:
    init_db(db_path)
    return CarrierHTTPServer((host, port), db_path)


def main() -> None:
    parser = argparse.ArgumentParser(description="Local HTTP mock carrier")
    parser.add_argument("--host", default=os.environ.get("CARRIER_HOST", "127.0.0.1"))
    parser.add_argument(
        "--port", type=int, default=int(os.environ.get("CARRIER_PORT", "9100"))
    )
    parser.add_argument("--db", default=os.environ.get("CARRIER_DB", "carrier_mock.db"))
    parser.add_argument("--drop-ship", type=int, default=0)
    parser.add_argument("--drop-cancel", type=int, default=0)
    args = parser.parse_args()

    httpd = build_server(args.db, args.host, args.port)
    if args.drop_ship:
        httpd.arm_drop("ship", args.drop_ship)
    if args.drop_cancel:
        httpd.arm_drop("cancel", args.drop_cancel)
    print(
        f"mock carrier listening on http://{args.host}:{args.port} "
        f"(db={Path(args.db).resolve()})",
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
