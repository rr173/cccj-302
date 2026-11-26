#!/usr/bin/env python3
"""本地端到端演示：门店补货订单 + 模拟承运 + 响应丢失 + 重启恢复。

直接运行（仅演示客户端使用标准库）::

    python3 demo_orders.py

脚本会：

1. 在临时目录启动独立的 HTTP 模拟承运服务 ``carrier_server.py``（SQLite 持久化）；
2. 启动现有 FastAPI/uvicorn 订单服务（同一个 SQLite 规则/业务库）；
3. 补录两本刊物共三个期次的库存，演示下单预留、幂等重放、内容冲突、
   跨地区共用库存、下单/发货前的发行规则检查、直接撤单；
4. 让承运方“确认发货后断开响应”，订单服务只得到不确定结果并保留预留；
5. **重启订单服务进程**，证明订单状态和预留已持久化；
6. 调用主动恢复入口 ``POST /api/admin/recover`` 收尾，看到唯一运单和正确库存；
7. 重启承运服务，证明运单/裁决跨重启仍在；
8. 再演示“承运结果未明 -> 撤单 -> 承运先确认取消（响应再丢失）-> 恢复后
   库存回补”的完整裁决路径。

全程包含断言；最后看到 ``演示完成：所有断言通过`` 即符合约定。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Http:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        expected_status: int | None = None,
        timeout: float = 15,
    ) -> tuple[int, dict[str, Any]]:
        data = None
        request_headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        if headers:
            request_headers.update(headers)
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers=request_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                status = response.status
                text = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            status = exc.code
            text = exc.read().decode("utf-8")
        payload = json.loads(text) if text else {}
        if expected_status is not None and status != expected_status:
            raise AssertionError(
                f"{method} {path} expected {expected_status}, got {status}:\n"
                + json.dumps(payload, ensure_ascii=False, indent=2)
            )
        return status, payload


def _wait_health(url: str, proc: subprocess.Popen[bytes], log_file: Any, label: str) -> None:
    deadline = time.time() + 45
    last: Exception | None = None
    while time.time() < deadline:
        if proc.poll() is not None:
            log_file.flush()
            raise RuntimeError(
                f"{label} exited early:\n"
                + Path(log_file.name).read_text(encoding="utf-8", errors="replace")[-4000:]
            )
        try:
            with urllib.request.urlopen(url + "/health", timeout=1) as resp:
                if resp.status == 200:
                    return
        except Exception as exc:  # still starting
            last = exc
            time.sleep(0.2)
    raise RuntimeError(f"{label} did not become healthy: {last}")


def start_order_server(db_path: Path, port: int, carrier_url: str):
    log_path = db_path.parent / "order-uvicorn.log"
    log_file = log_path.open("ab")
    env = dict(os.environ)
    env["RULES_DB"] = str(db_path)
    env["CARRIER_BASE_URL"] = carrier_url
    # Force real HTTP carrier even if the outer shell defaults to embedded.
    env["CARRIER_MODE"] = "http"
    env["CARRIER_TIMEOUT"] = "5"
    env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    cmd = [
        sys.executable, "-m", "uvicorn", "app.main:app",
        "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning",
    ]
    proc = subprocess.Popen(
        cmd, cwd=PROJECT_ROOT, env=env, stdout=log_file, stderr=subprocess.STDOUT
    )
    _wait_health(f"http://127.0.0.1:{port}", proc, log_file, "order service")
    return proc, log_file


def start_carrier(db_path: Path, port: int):
    log_path = db_path.parent / "carrier.log"
    log_file = log_path.open("ab")
    cmd = [
        sys.executable, str(PROJECT_ROOT / "carrier_server.py"),
        "--host", "127.0.0.1", "--port", str(port), "--db", str(db_path),
    ]
    proc = subprocess.Popen(
        cmd, cwd=PROJECT_ROOT, stdout=log_file, stderr=subprocess.STDOUT
    )
    _wait_health(f"http://127.0.0.1:{port}", proc, log_file, "carrier")
    return proc, log_file


def stop_proc(proc: subprocess.Popen[bytes], log_file: Any) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    try:
        log_file.close()
    except Exception:
        pass


def banner(title: str) -> None:
    print("\n" + "=" * 80)
    print(title)
    print("-" * 80)


def show(title: str, value: Any) -> None:
    print(f"\n{title}")
    print(json.dumps(value, ensure_ascii=False, indent=2))


def counts(http: Http, issue_id: str) -> dict[str, int]:
    _, body = http.request("GET", f"/api/issues/{issue_id}", expected_status=200)
    return {k: body[k] for k in ("total", "available", "reserved", "shipped")}


def main() -> None:
    demo_dir = Path(tempfile.mkdtemp(prefix="replenishment-demo-"))
    rules_db = demo_dir / "rules.db"
    carrier_db = demo_dir / "carrier.db"
    order_port = find_free_port()
    carrier_port = find_free_port()
    order_url = f"http://127.0.0.1:{order_port}"
    carrier_url = f"http://127.0.0.1:{carrier_port}"
    api = Http(order_url)
    carrier = Http(carrier_url)

    print(f"临时目录: {demo_dir}")
    print(f"订单服务: {order_url} (RULES_DB={rules_db})")
    print(f"承运服务: {carrier_url} (CARRIER_DB={carrier_db})")

    carrier_proc, carrier_log = start_carrier(carrier_db, carrier_port)
    order_proc, order_log = start_order_server(rules_db, order_port, carrier_url)
    try:
        # 1. Catalog + stock ------------------------------------------------
        banner("1. 建立期次并由仓库补录库存（同一期库存各地区共用）")
        api.request(
            "POST", "/api/v2/publications",
            {"id": "mag2", "name": "第二刊物"}, expected_status=201,
        )
        issues = [
            ("DEMO-W01", "demo", "示例周刊 2026 第1期", 10),
            ("DEMO-W02", "demo", "示例周刊 2026 第2期", 5),
            ("MAG2-M01", "mag2", "第二刊物 2026 创刊号", 7),
        ]
        for iid, pid, label, stock in issues:
            api.request(
                "POST", "/api/issues",
                {"id": iid, "publication_id": pid, "label": label},
                expected_status=201,
            )
            api.request(
                "POST", f"/api/issues/{iid}/stock-in", {"amount": stock},
                expected_status=200,
            )
        for iid, *_ in issues:
            print(iid, counts(api, iid))

        # 2. Order + idempotency + conflict --------------------------------
        banner("2. 下单 ORD-1（CN，三个期次）：整单有货且允许发行 -> 预留成功")
        order_body = {
            "order_no": "ORD-1",
            "region_code": "CN",
            "lines": [
                {"issue_id": "DEMO-W01", "quantity": 3},
                {"issue_id": "DEMO-W02", "quantity": 2},
                {"issue_id": "MAG2-M01", "quantity": 1},
            ],
        }
        status, order1 = api.request("POST", "/api/orders", order_body, expected_status=201)
        print("首次下单:", status, order1["status"])
        show("DEMO-W01 预留后库存:", counts(api, "DEMO-W01"))

        # Same content, shuffled lines + alias field names -> original order.
        replay_body = {
            "order_id": "ORD-1", "region": "CN",
            "items": [
                {"issue": "MAG2-M01", "qty": 1},
                {"issue": "DEMO-W01", "copies": 3},
                {"issue_id": "DEMO-W02", "quantity": 2},
            ],
        }
        status, replay = api.request("POST", "/api/orders", replay_body, expected_status=200)
        assert replay["order_no"] == "ORD-1"
        assert replay == order1
        print("\n相同内容换字段名/行顺序重放:", status, "-> 返回原订单 ORD-1，未重复预留（响应体与首次完全一致）")

        changed = dict(order_body)
        changed["lines"] = [
            {"issue_id": "DEMO-W01", "quantity": 4},
            {"issue_id": "DEMO-W02", "quantity": 2},
            {"issue_id": "MAG2-M01", "quantity": 1},
        ]
        status, conflict = api.request("POST", "/api/orders", changed)
        assert status == 409 and conflict["error"] == "order_content_conflict"
        print("同单号不同内容:", status, conflict["error"])
        assert counts(api, "DEMO-W01")["reserved"] == 3

        # 3. Shared stock + order-time rule + ship block + direct cancel ----
        banner("3. 跨地区共用库存；下单规则校验；发货前停发拦截与直接撤单")
        status, blocked_order = api.request(
            "POST", "/api/orders",
            {"order_no": "ORD-US-BAD", "region_code": "US",
             "lines": [{"issue_id": "DEMO-W01", "quantity": 1}]},
        )
        assert status == 409 and "distribution_not_allowed" in blocked_order["details"]["reasons"]
        print("US 默认不允许 demo 发行 -> 下单被拒:", blocked_order["error"])

        api.request(
            "PATCH", "/api/v2/publications/demo",
            {"choices": {"US": "allow"}}, expected_status=200,
        )
        _, order2 = api.request(
            "POST", "/api/orders",
            {"order_no": "ORD-2", "region_code": "US",
             "lines": [{"issue_id": "DEMO-W01", "quantity": 7}]},
            expected_status=201,
        )
        print("显式 allow US 后 ORD-2 预留 7 册；W01:", counts(api, "DEMO-W01"))
        status, short = api.request(
            "POST", "/api/orders",
            {"order_no": "ORD-2B", "region_code": "CN",
             "lines": [{"issue_id": "DEMO-W01", "quantity": 1}]},
        )
        assert status == 409 and short["details"]["stock"][0]["available"] == 0
        print("剩余可订为 0，新单整单拒绝:", short["error"])

        api.request(
            "PATCH", "/api/v2/publications/demo",
            {"choices": {"US": "stop"}}, expected_status=200,
        )
        status, ship_blocked = api.request("POST", "/api/orders/ORD-2/ship")
        assert status == 409 and ship_blocked["error"] == "ship_blocked_by_rules"
        print("首次发货复检发现 US 已停发 -> 不交给承运方:", ship_blocked["error"])
        status, carrier_lookup = carrier.request("GET", "/carrier/orders/ORD-2")
        assert status == 404
        print("承运方查无 ORD-2（确实未交出）: 404")

        _, canceled2 = api.request("POST", "/api/orders/ORD-2/cancel", expected_status=200)
        assert canceled2["cancel_kind"] == "direct"
        print("尚未受理发货，直接撤单并释放预留；W01:", counts(api, "DEMO-W01"))
        assert counts(api, "DEMO-W01") == {
            "total": 10, "available": 7, "reserved": 3, "shipped": 0
        }

        # 4. Headline: carrier confirms, response drops ---------------------
        banner("4. 承运方确认发货但断开响应（故障注入：丢弃首次 ship 响应）")
        carrier.request("POST", "/admin/faults", {"drop_next_ship": 1}, expected_status=200)
        status, ship_pending = api.request("POST", "/api/orders/ORD-1/ship")
        assert status == 202, (status, ship_pending)
        assert ship_pending["status"] == "accepted"
        print("订单服务发货请求返回:", status, ship_pending["status"],
              "| carrier_state =", ship_pending["carrier_state"])
        print("调用承运 HTTP 的错误（已被安全保留为不确定）:",
              ship_pending.get("last_carrier_error"))

        status, carrier_order = carrier.request(
            "GET", "/carrier/orders/ORD-1", expected_status=200
        )
        assert carrier_order["status"] == "shipped" and carrier_order["waybill_no"]
        waybill = carrier_order["waybill_no"]
        print("承运方实际上已确认:", json.dumps(carrier_order, ensure_ascii=False))

        before_restart = api.request("GET", "/api/orders/ORD-1", expected_status=200)[1]
        assert before_restart["status"] == "accepted"
        assert counts(api, "DEMO-W01")["reserved"] == 3
        print("订单侧仍为 accepted，预留未动；W01:", counts(api, "DEMO-W01"))

        # 5. Restart the order service --------------------------------------
        banner("5. 重启订单服务进程（同一个 RULES_DB，承运地址不变）")
        stop_proc(order_proc, order_log)
        print("订单服务已停止，重新启动 ...")
        order_proc, order_log = start_order_server(rules_db, order_port, carrier_url)
        after_restart = api.request("GET", "/api/orders/ORD-1", expected_status=200)[1]
        assert after_restart["status"] == "accepted"
        assert after_restart["waybill_no"] is None
        assert counts(api, "DEMO-W01")["reserved"] == 3
        print("重启后订单仍是 accepted，预留依旧保留（没有半套发货/动账）")

        # 6. Active recovery entry ------------------------------------------
        banner("6. 调用主动恢复入口 POST /api/admin/recover 收尾")
        _, recovered = api.request("POST", "/api/admin/recover", expected_status=200)
        assert recovered["finalized_count"] == 1, recovered
        assert recovered["finalized"][0]["waybill_no"] == waybill
        show("恢复结果:", recovered)

        _, order_done = api.request("GET", "/api/orders/ORD-1", expected_status=200)
        assert order_done["status"] == "shipped"
        assert order_done["waybill_no"] == waybill
        expected_final = {
            "DEMO-W01": {"total": 10, "available": 7, "reserved": 0, "shipped": 3},
            "DEMO-W02": {"total": 5, "available": 3, "reserved": 0, "shipped": 2},
            "MAG2-M01": {"total": 7, "available": 6, "reserved": 0, "shipped": 1},
        }
        for iid, expected in expected_final.items():
            actual = counts(api, iid)
            assert actual == expected, (iid, actual, expected)
            print(iid, actual)
        print("预留已转为已发，可订 = 累计库存 - 预留 - 已发，全部正确。")

        _, again = api.request("POST", "/api/admin/recover", expected_status=200)
        assert again["finalized_count"] == 0
        assert api.request("GET", "/api/orders/ORD-1")[1]["waybill_no"] == waybill
        print("再次恢复: finalized_count=0，运单不变，不重复动账。")

        status, late_cancel = api.request("POST", "/api/orders/ORD-1/cancel")
        assert status == 409 and late_cancel["error"] == "order_already_shipped"
        status, carrier_cancel = carrier.request(
            "POST", "/carrier/cancellations", {"order_no": "ORD-1"}
        )
        assert status == 409 and carrier_cancel["waybill_no"] == waybill
        print("迟到撤单在订单侧:", late_cancel["error"], "；承运侧:",
              carrier_cancel["reason"], "且同一运单", waybill)

        # 7. Carrier restart persistence ------------------------------------
        banner("7. 重启承运服务：裁决与唯一运单跨重启保存")
        stop_proc(carrier_proc, carrier_log)
        carrier_proc, carrier_log = start_carrier(carrier_db, carrier_port)
        _, persisted = carrier.request(
            "GET", "/carrier/orders/ORD-1", expected_status=200
        )
        assert persisted["status"] == "shipped"
        assert persisted["waybill_no"] == waybill
        print("承运重启后仍查到 shipped +", persisted["waybill_no"])

        # 8. Carrier-adjudicated cancellation -------------------------------
        banner("8. 撤单由承运结果裁决：承运先确认取消（响应丢失）-> 恢复后回补")
        stop_proc(carrier_proc, carrier_log)
        _, order3 = api.request(
            "POST", "/api/orders",
            {"order_no": "ORD-3", "region_code": "CN",
             "lines": [{"issue_id": "DEMO-W01", "quantity": 2}]},
            expected_status=201,
        )
        assert counts(api, "DEMO-W01")["reserved"] == 2
        status, ship_unknown = api.request("POST", "/api/orders/ORD-3/ship", timeout=20)
        assert status == 202 and ship_unknown["status"] == "accepted"
        print("承运停机时发货: 202 accepted，预留保留；W01:", counts(api, "DEMO-W01"))

        carrier_proc, carrier_log = start_carrier(carrier_db, carrier_port)
        carrier.request("POST", "/admin/faults", {"drop_next_cancel": 1}, expected_status=200)
        status, cancel_pending = api.request("POST", "/api/orders/ORD-3/cancel")
        assert status == 202 and cancel_pending["carrier_pending"] is True
        mid = api.request("GET", "/api/orders/ORD-3", expected_status=200)[1]
        assert mid["status"] == "accepted"
        assert counts(api, "DEMO-W01")["reserved"] == 2
        print("承运已确认取消但响应丢失；订单侧仍保留预留，未见半套结果。")

        _, recovered3 = api.request(
            "POST", "/api/orders/ORD-3/recover", expected_status=200
        )
        assert recovered3["status"] == "canceled"
        assert recovered3["cancel_kind"] == "carrier"
        final_w01 = counts(api, "DEMO-W01")
        assert final_w01 == {"total": 10, "available": 7, "reserved": 0, "shipped": 3}
        print("恢复后按承运裁决取消，预留释放；W01:", final_w01)
        print("（最终已发始终只有 ORD-1 的 3 册，运单", waybill, "唯一）")

        banner("演示完成：所有断言通过 ✅")
        print(f"订单服务日志: {demo_dir / 'order-uvicorn.log'}")
        print(f"承运服务日志: {demo_dir / 'carrier.log'}")
        print(f"数据库保留在: {demo_dir}")
    finally:
        if order_proc.poll() is None:
            stop_proc(order_proc, order_log)
        if carrier_proc.poll() is None:
            stop_proc(carrier_proc, carrier_log)


if __name__ == "__main__":
    main()
