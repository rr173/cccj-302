#!/usr/bin/env python3
"""本地端到端演示：同一期两批货，只召回其中一批（按印刷批次召回）。

直接运行（仅演示客户端使用标准库）::

    python3 demo_recall.py

脚本会在临时目录启动真实的承运子进程和 Uvicorn 订单服务子进程，演示：

1. 同一期次 ``DEMO-W01`` 分两批入库（``B1``=10、``B2``=5），客户可以分次入库；
2. 四张单：
   - ``PO-SHIP``：4 册，首次受理时装箱 ``B1`` 4 册，承运确认已发；
   - ``PO-PENDING``：2 册，首次受理时装箱 ``B1`` 2 册，承运确认但响应丢失，
     订单停在 ``accepted``（结果未定，不能报成已发/可用）；
   - ``PO-OK``：3 册，召回前已预留；
   - ``PO-BLOCK``：3 册，召回前已预留；
3. 召回 ``B1``：
   - 仓库内尚未锁定给已受理发货的 4 册立即隔离（``quarantined_units``），
     不能再用于新订单或后续发货；
   - 四张预留订单都不撤单，预留保留；
4. ``PO-OK`` 能用同期的健康批次 ``B2`` 凑齐整单且原发行规则仍允许 -> 正常发货；
   ``PO-BLOCK`` 健康库存不足 -> ``ship_blocked_by_recall``，保留预留等待补货/撤单；
5. 恢复 ``PO-PENDING``：承运查询确认已发并生成唯一运单，按实际批次 ``B1`` 追缴；
6. 召回详情区分：库内隔离册数、受影响且承运结果未定的订单/册数、
   已确认发出的运单及其应追缴/已退回册数；
7. 仓库按运单登记退回单：允许分次、同号同内容重试不重复入账、异内容冲突、
   累计不能超过该运单发出的召回批次数量；退回不重新变为可订。

看到 ``召回演示完成：所有断言通过 ✅`` 即符合约定。
"""

from __future__ import annotations

import sys
from pathlib import Path

from demo_orders import (
    Http,
    banner,
    find_free_port,
    show,
    start_carrier,
    start_order_server,
    stop_proc,
)


def issue_full(api: Http, issue_id: str) -> dict[str, int]:
    _, body = api.request("GET", f"/api/issues/{issue_id}", expected_status=200)
    return {
        k: body[k]
        for k in (
            "total",
            "available",
            "reserved",
            "shipped",
            "quarantined",
            "uncovered_reserved_units",
        )
    }


def main() -> None:
    import tempfile

    demo_dir = Path(tempfile.mkdtemp(prefix="recall-demo-"))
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
        # 1. Same issue, two print batches ---------------------------------
        banner("1. 同一期次分两批入库：B1=10、B2=5（按批登记批号与册数）")
        api.request(
            "POST", "/api/issues",
            {"id": "DEMO-W01", "publication_id": "demo", "label": "示例周刊 2026 第1期"},
            expected_status=201,
        )
        api.request(
            "POST", "/api/issues/DEMO-W01/stock-in",
            {"amount": 10, "batch_no": "B1"}, expected_status=200,
        )
        api.request(
            "POST", "/api/issues/DEMO-W01/stock-in",
            {"amount": 5, "batch_no": "B2"}, expected_status=200,
        )
        show("期次库存:", issue_full(api, "DEMO-W01"))
        show("批次明细:", api.request("GET", "/api/issues/DEMO-W01/batches")[1]["batches"])

        # 2. Four orders ----------------------------------------------------
        banner("2. 四张单先预留；PO-SHIP 与 PO-PENDING 先受理发货")
        orders = {
            "PO-SHIP": 4,
            "PO-PENDING": 2,
            "PO-OK": 3,
            "PO-BLOCK": 3,
        }
        for order_no, qty in orders.items():
            api.request(
                "POST", "/api/orders",
                {"order_no": order_no, "region_code": "CN",
                 "lines": [{"issue_id": "DEMO-W01", "quantity": qty}]},
                expected_status=201,
            )
            print(f"{order_no}: 预留 {qty} 册 ->", api.request(
                "GET", f"/api/orders/{order_no}")[1]["status"])
        show("预留后库存:", issue_full(api, "DEMO-W01"))

        _, shipped = api.request("POST", "/api/orders/PO-SHIP/ship", expected_status=200)
        assert shipped["status"] == "shipped" and shipped["waybill_no"]
        print("PO-SHIP 已发，装箱批次:", shipped["lines"][0]["batches"])
        waybill_ship = shipped["waybill_no"]

        carrier.request("POST", "/admin/faults", {"drop_next_ship": 1}, expected_status=200)
        status, pending = api.request("POST", "/api/orders/PO-PENDING/ship")
        assert status == 202 and pending["status"] == "accepted"
        print("PO-PENDING 承运已确认但响应丢失 -> 202 accepted（结果未定，"
              "不报成已发/可用），装箱批次:", pending["lines"][0]["batches"])
        show("受理后库存（B1 的 6 册已锁定给已受理/已发，不能算可订）:",
             issue_full(api, "DEMO-W01"))

        # 3. Recall only B1 -------------------------------------------------
        banner("3. 只召回 B1：同期的 B2 不受影响")
        _, recall = api.request(
            "POST", "/api/recalls",
            {"issue_id": "DEMO-W01", "batch_no": "B1", "reason": "印刷批次错误"},
            expected_status=201,
        )
        assert recall["quarantined_units"] == 4  # 10 - 4 shipped - 2 accepted
        show("召回详情（B1 未锁定给已受理发货的 4 册立即隔离）:", {
            "recall_id": recall["recall_id"],
            "batch_no": recall["batch_no"],
            "quarantined_units": recall["quarantined_units"],
            "affected_pending_orders": recall["affected_pending_orders"],
            "shipped_waybills": recall["shipped_waybills"],
        })
        show("召回后库存（available 只含健康库存）:", issue_full(api, "DEMO-W01"))
        assert issue_full(api, "DEMO-W01")["quarantined"] == 4

        _, again = api.request(
            "POST", "/api/recalls",
            {"issue_id": "DEMO-W01", "batch_no": "B1"}, expected_status=200,
        )
        assert again["recall_id"] == recall["recall_id"]
        print("重复发起同一批召回 -> 返回同一次召回 id", again["recall_id"])

        # 4. Healthy orders still ship; blocked order keeps reservation ----
        banner("4. PO-OK 用 B2 凑齐整单可正常发货；PO-BLOCK 保留预留等待补货/撤单")
        _, ok = api.request("POST", "/api/orders/PO-OK/ship", expected_status=200)
        assert ok["status"] == "shipped"
        assert ok["lines"][0]["batches"] == [
            {"batch_no": "B2", "quantity": 3, "recalled": False,
             "shipped": 3, "returned": 0}
        ]
        print("PO-OK 只用未召回的 B2 发货:", ok["lines"][0]["batches"])

        status, blocked = api.request("POST", "/api/orders/PO-BLOCK/ship")
        assert status == 409 and blocked["error"] == "ship_blocked_by_recall"
        order = api.request("GET", "/api/orders/PO-BLOCK", expected_status=200)[1]
        assert order["status"] == "reserved" and order["carrier_state"] == "idle"
        print("PO-BLOCK 健康库存不足 ->", blocked["error"],
              "| 仍为", order["status"], "，未撤单")
        show("此时库存:", issue_full(api, "DEMO-W01"))

        # 5. Recover pending order -----------------------------------------
        banner("5. 恢复 PO-PENDING：承运查询确认已发，按实际批次 B1 追缴")
        _, recovered = api.request("POST", "/api/orders/PO-PENDING/recover",
                                   expected_status=200)
        assert recovered["status"] == "shipped"
        assert recovered["waybill_no"]
        waybill_pending = recovered["waybill_no"]
        assert recovered["lines"][0]["batches"][0]["batch_no"] == "B1"
        print("PO-PENDING 恢复为 shipped，运单", waybill_pending,
              "，装箱批次:", recovered["lines"][0]["batches"])

        # 6. Recall detail --------------------------------------------------
        banner("6. 召回详情：隔离册数 / 结果未定订单 / 已发运单应追缴与已退回")
        _, detail = api.request("GET", f"/api/recalls/{recall['recall_id']}",
                                expected_status=200)
        show("召回详情:", {
            "quarantined_units": detail["quarantined_units"],
            "affected_pending_orders": detail["affected_pending_orders"],
            "affected_pending_units": detail["affected_pending_units"],
            "shipped_waybills": detail["shipped_waybills"],
            "shipped_recalled_units": detail["shipped_recalled_units"],
            "returned_units": detail["returned_units"],
            "outstanding_units": detail["outstanding_units"],
        })
        assert detail["affected_pending_orders"] == []
        assert detail["shipped_recalled_units"] == 6
        waybills = {w["waybill_no"]: w for w in detail["shipped_waybills"]}
        assert set(waybills) == {waybill_ship, waybill_pending}

        # 6b. Restart order service: frozen packing + recall survive ------
        banner("6b. 重启订单服务：已受理/已发的装箱批次与召回进度不变")
        stop_proc(order_proc, order_log)
        order_proc, order_log = start_order_server(rules_db, order_port, carrier_url)
        for order_no, expected_batch in (
            ("PO-SHIP", "B1"),
            ("PO-PENDING", "B1"),
            ("PO-OK", "B2"),
        ):
            _, order = api.request("GET", f"/api/orders/{order_no}",
                                   expected_status=200)
            assert order["lines"][0]["batches"][0]["batch_no"] == expected_batch
            print(f"{order_no} 重启后装箱批次仍是", expected_batch,
                  "| 状态", order["status"])
        _, detail_after_restart = api.request(
            "GET", f"/api/recalls/{recall['recall_id']}", expected_status=200
        )
        assert detail_after_restart["quarantined_units"] == 4

        # 7. Warehouse returns ---------------------------------------------
        banner("7. 仓库按运单分次退回：RET-1 退 3 册，RET-2 再退 1 册")
        _, ret1 = api.request(
            "POST", "/api/returns",
            {"return_no": "RET-1", "recall_id": recall["recall_id"],
             "waybill_no": waybill_ship, "lines": [{"quantity": 3}]},
            expected_status=201,
        )
        print("RET-1 退回", ret1["total_units"], "册")
        _, ret1b = api.request(
            "POST", "/api/returns",
            {"return_no": "RET-1", "recall_id": recall["recall_id"],
             "waybill_no": waybill_ship, "lines": [{"quantity": 3}]},
            expected_status=200,
        )
        assert ret1b["replayed"] is True and ret1b["return_id"] == ret1["return_id"]
        print("同号同内容重试 -> replayed，未重复入账")

        status, conflict = api.request(
            "POST", "/api/returns",
            {"return_no": "RET-1", "recall_id": recall["recall_id"],
             "waybill_no": waybill_ship, "lines": [{"quantity": 2}]},
        )
        assert status == 409 and conflict["error"] == "return_content_conflict"
        print("同号异内容 ->", conflict["error"])

        status, over = api.request(
            "POST", "/api/returns",
            {"return_no": "RET-2", "recall_id": recall["recall_id"],
             "waybill_no": waybill_ship, "quantity": 3},
        )
        assert status == 409 and over["error"] == "return_exceeds_shipped"
        print("累计超过该运单发出的召回批次数量 ->", over["error"],
              "| 剩余可退", over["details"]["remaining"])

        api.request(
            "POST", "/api/returns",
            {"return_no": "RET-2", "recall_id": recall["recall_id"],
             "waybill_no": waybill_ship, "quantity": 1},
            expected_status=201,
        )
        _, detail2 = api.request("GET", f"/api/recalls/{recall['recall_id']}",
                                 expected_status=200)
        wb = {w["waybill_no"]: w for w in detail2["shipped_waybills"]}
        show("退回后召回详情（退回另计，不重新变为可订）:", {
            "issue": issue_full(api, "DEMO-W01"),
            "waybill": waybill_ship,
            "recalled_units": wb[waybill_ship]["recalled_units"],
            "returned_units": wb[waybill_ship]["returned_units"],
            "outstanding_units": wb[waybill_ship]["outstanding_units"],
        })
        assert wb[waybill_ship]["returned_units"] == 4
        assert wb[waybill_ship]["outstanding_units"] == 0
        assert detail2["returned_units"] == 4
        # Returns never turn back into orderable stock and the shipment stays.
        issue_now = issue_full(api, "DEMO-W01")
        assert issue_now["available"] == 0  # healthy B2 exhausted; PO-BLOCK still reserved
        assert issue_now["uncovered_reserved_units"] == 1
        assert api.request("GET", "/api/orders/PO-SHIP", expected_status=200)[1][
            "status"
        ] == "shipped"

        # 8. New orders cannot use quarantined stock -----------------------
        banner("8. 新订单不能占用隔离库存；旧式无批号入库仍可用")
        status, rejected = api.request(
            "POST", "/api/orders",
            {"order_no": "PO-NEW", "region_code": "CN",
             "lines": [{"issue_id": "DEMO-W01", "quantity": 3}]},
        )
        assert status == 409
        print("健康可订仅", issue_full(api, "DEMO-W01")["available"],
              "册，PO-NEW 需 3 册 ->", rejected["error"])

        api.request(
            "POST", "/api/issues",
            {"id": "LEGACY-W02", "publication_id": "demo", "label": "旧库期次"},
            expected_status=201,
        )
        # 不填批号的入库 = 无批号库存，继续可用（兼容旧仓库）。
        api.request("POST", "/api/issues/LEGACY-W02/stock-in",
                    {"amount": 4}, expected_status=200)
        assert api.request("GET", "/api/issues/LEGACY-W02/batches",
                           expected_status=200)[1]["batches"][0]["batch_no"] is None
        api.request("POST", "/api/orders",
                    {"order_no": "LEGACY-ORD", "region_code": "CN",
                     "lines": [{"issue_id": "LEGACY-W02", "quantity": 2}]},
                    expected_status=201)
        _, legacy = api.request("POST", "/api/orders/LEGACY-ORD/ship",
                                expected_status=200)
        assert legacy["lines"][0]["batches"][0]["batch_no"] is None
        print("旧式无批号入库可下单并发货，装箱批次为 None（不补猜历史批次）")

        banner("召回演示完成：所有断言通过 ✅")
        print(f"订单服务日志: {demo_dir / 'order-uvicorn.log'}")
        print(f"承运服务日志: {demo_dir / 'carrier.log'}")
        print(f"数据库保留在: {demo_dir}")
    finally:
        if order_proc.poll() is None:
            stop_proc(order_proc, order_log)
        if carrier_proc.poll() is None:
            stop_proc(carrier_proc, carrier_log)


if __name__ == "__main__":
    sys.exit(main())
