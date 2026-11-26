#!/usr/bin/env python3
"""CLI recovery trigger for orders stuck in an accepted/uncertain state.

Calls the running order service's recovery endpoint over HTTP::

    python3 -m app.recover
    python3 -m app.recover --base-url http://127.0.0.1:8000
    python3 -m app.recover --order-no ORD-123

It is safe to run repeatedly and concurrently: carrier calls are idempotent
and every local stock transition is compare-and-set with an idempotency key.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Trigger replenishment-order recovery")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("ORDER_SERVICE_URL", "http://127.0.0.1:8000"),
    )
    parser.add_argument("--order-no", default=None, help="recover just one order")
    args = parser.parse_args(argv)

    if args.order_no:
        method_path = ("POST", f"/api/orders/{args.order_no}/recover")
    else:
        method_path = ("POST", "/api/admin/recover")

    req = urllib.request.Request(
        args.base_url.rstrip("/") + method_path[1],
        method=method_path[0],
        data=b"{}",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = resp.status
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        status = exc.code
        payload = json.loads(exc.read().decode("utf-8") or "{}")
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"recovery request failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    print(json.dumps({"status_code": status, **payload}, ensure_ascii=False, indent=2))
    return 0 if 200 <= status < 300 else 1


if __name__ == "__main__":
    raise SystemExit(main())
