#!/usr/bin/env python3
"""寄售（consignment）从下单到按门店结账的端到端接口示例。

发货不等于卖出：仓库发货、库存和召回仍走原补货订单业务；本示例只演示叠加在
其上的寄售账务——门店编号与各期寄售单价随订单固定、按运单/期次/批次报实销、
部分更正、未售+已售混合退回、召回实物验收，以及按门店一次性结清的结算单。

直接运行（客户端只用标准库，服务用内嵌模拟承运，无需外部进程）::

    python3 demo_consignment.py

脚本使用真实的 Uvicorn 子进程 + 临时 SQLite 文件，演示并断言：

1. 寄售下单：在普通订单内容之外携带门店编号与每期寄售单价（正整数分）；
   同号重试内容一致返回原单，改门店或改单价即 409 冲突；普通订单不会变成寄售；
2. 发货走原业务，只有承运确认已发的寄售货才能报实销；实销精确到运单/期次/批次，
   无批号货单独计，不能借用别家门店或别的批次份额；
3. 实销更正按原实销单部分扣减，不覆盖原记录、不产生实物退回；
4. 一笔寄售退回同时含未售册数（只减可报售、不动货款）和已售册数（按原单价冲减
   货款），合计等于实际退回册数；退回的货不会重新变成可报售或可订；
5. 召回只登记实物、不冲账；仓库实物入口不能绕过寄售的运单恒等式；
6. 结算单把一家门店当时尚未结账的实销/更正/已售退回一次结清，给出每项来源单号、
   册数、金额与合计（允许零或负合计）；账单生成后不改写，之后发生的更正/退回由
   后续账单体现；
7. 按寄售运单查询各期各批的净已售、已收回、还可报售册数；
8. 所有业务单号各自幂等：重送原内容不重复入账，换内容报冲突。

看到 ``寄售演示完成：所有断言通过 ✅`` 即符合约定。
"""

from __future__ import annotations

import json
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


def main() -> None:
    import tempfile

    demo_dir = Path(tempfile.mkdtemp(prefix="consignment-demo-"))
    rules_db = demo_dir / "rules.db"
    carrier_db = demo_dir / "carrier.db"
    order_port = find_free_port()
    carrier_port = find_free_port()
    base_url = f"http://127.0.0.1:{order_port}"
    carrier_url = f"http://127.0.0.1:{carrier_port}"
    api = Http(base_url)

    print(f"临时目录: {demo_dir}")
    print(f"订单/寄售服务: {base_url} (RULES_DB={rules_db})")
    print(f"模拟承运服务: {carrier_url} (CARRIER_DB={carrier_db})")

    # Real standalone HTTP carrier + the order service, exactly like
    # demo_orders.py / demo_recall.py, so shipping goes through the actual
    # carrier confirmation path.
    carrier_proc, carrier_log = start_carrier(carrier_db, carrier_port)
    proc, log_file = start_order_server(rules_db, order_port, carrier_url)
    try:
        issue = "DEMO-CONS-W01"

        # 1. 库存：同期两个印刷批次 + 无批号库存 ----------------------------
        banner("1. 同一期次分两批入库（B1=10、B2=5），另有 3 册无批号库存")
        api.request(
            "POST",
            "/api/issues",
            {
                "id": issue,
                "publication_id": "demo",
                "label": "示例周刊 2026 寄售第1期",
            },
            expected_status=201,
        )
        api.request(
            "POST", f"/api/issues/{issue}/stock-in",
            {"amount": 10, "batch_no": "B1"}, expected_status=200,
        )
        api.request(
            "POST", f"/api/issues/{issue}/stock-in",
            {"amount": 5, "batch_no": "B2"}, expected_status=200,
        )
        api.request(
            "POST", f"/api/issues/{issue}/stock-in",
            {"amount": 3}, expected_status=200,
        )

        # 2. 寄售下单：门店 + 每期单价随订单固定 -----------------------------
        banner("2. 下寄售单 CO-CONS：门店 ST-001，寄售单价 120 分/册")
        order_payload = {
            "order_no": "CO-CONS",
            "region_code": "CN",
            "consignment": {
                "store_code": "ST-001",
                "prices": {issue: 120},  # 正整数分，随订单固定
            },
            "lines": [{"issue_id": issue, "quantity": 8}],
        }
        _, order = api.request("POST", "/api/orders", order_payload, expected_status=201)
        assert order["is_consignment"] is True
        assert order["consignment"]["store_code"] == "ST-001"
        assert order["consignment"]["prices"] == {issue: 120}

        # 同号同内容重试 -> 原单（200 幂等重放）。
        status, replay = api.request("POST", "/api/orders", order_payload)
        assert status == 200 and replay["order_no"] == "CO-CONS"

        # 改单价 / 改门店 -> 409，门店和单价属于同号重试要比较的内容。
        changed_price = json.loads(json.dumps(order_payload))
        changed_price["consignment"]["prices"][issue] = 999
        status, body = api.request("POST", "/api/orders", changed_price)
        assert status == 409 and body["error"] == "order_content_conflict"
        changed_store = json.loads(json.dumps(order_payload))
        changed_store["consignment"]["store_code"] = "ST-OTHER"
        status, body = api.request("POST", "/api/orders", changed_store)
        assert status == 409 and body["error"] == "order_content_conflict"
        print("门店/单价固定：同号改单价或改门店均 409；普通订单不受影响（见下）")

        # 普通订单保持普通，不自动变成寄售。
        api.request(
            "POST",
            "/api/orders",
            {
                "order_no": "PO-NORMAL",
                "region_code": "CN",
                "lines": [{"issue_id": issue, "quantity": 1}],
            },
            expected_status=201,
        )
        _, normal = api.request("GET", "/api/orders/PO-NORMAL", expected_status=200)
        assert normal["is_consignment"] is False

        # 3. 发货走原业务；未发货不能报实销 ----------------------------------
        banner("3. 发货（原承运流程）；只有确认发出的寄售货可报实销")
        status, body = api.request(
            "POST",
            "/api/consignment/sales",
            {
                "sale_no": "SL-EARLY",
                "order_no": "CO-CONS",
                "lines": [{"issue_id": issue, "batch_no": "B1", "quantity": 1}],
            },
        )
        assert status == 409 and body["error"] == "consignment_not_shipped"

        _, shipped = api.request(
            "POST", "/api/orders/CO-CONS/ship", expected_status=200
        )
        waybill = shipped["waybill_no"]
        print(f"承运确认已发，运单号 {waybill}；装箱批次：")
        show("装箱（冻结，不随重试改写）", shipped["lines"][0]["batches"])
        # 8 册先用完 B1 中的 8 册（B1 共 10 册）。
        assert {b["batch_no"]: b["quantity"] for b in shipped["lines"][0]["batches"]} == {
            "B1": 8
        }

        # 4. 实销单：精确到运单/期次/批次 -----------------------------------
        banner("4. 报实销 SL-1：B1 批次 5 册（不能借用别的门店/批次）")
        sale_payload = {
            "sale_no": "SL-1",
            "waybill_no": waybill,
            "lines": [{"issue_id": issue, "batch_no": "B1", "quantity": 5}],
        }
        _, sale = api.request(
            "POST", "/api/consignment/sales", sale_payload, expected_status=201
        )
        assert sale["store_code"] == "ST-001"
        assert sale["lines"][0]["unit_price_cents"] == 120
        assert sale["total_amount_cents"] == 5 * 120  # 600 分

        # 运单上没有的批次不能报（无法借用份额）。
        status, body = api.request(
            "POST",
            "/api/consignment/sales",
            {
                "sale_no": "SL-BORROW",
                "waybill_no": waybill,
                "lines": [{"issue_id": issue, "batch_no": "B2", "quantity": 1}],
            },
        )
        assert status == 409 and body["error"] == "batch_not_on_waybill"

        # 超过还可报售册数整单拒绝。
        status, body = api.request(
            "POST",
            "/api/consignment/sales",
            {
                "sale_no": "SL-OVER",
                "waybill_no": waybill,
                "lines": [{"issue_id": issue, "batch_no": "B1", "quantity": 4}],
            },
        )
        assert status == 409 and body["error"] == "sale_exceeds_reportable"
        assert body["details"]["reportable"] == 3

        # 同号重放不重复入账；换内容冲突。
        status, replay_sale = api.request(
            "POST", "/api/consignment/sales", sale_payload
        )
        assert status == 200 and replay_sale["sale_id"] == sale["sale_id"]
        changed = json.loads(json.dumps(sale_payload))
        changed["lines"][0]["quantity"] = 4
        status, body = api.request("POST", "/api/consignment/sales", changed)
        assert status == 409 and body["error"] == "sale_content_conflict"

        # 5. 实销更正：部分扣减，不覆盖原记录、无实物退回 --------------------
        banner("5. 实销更正 CR-1：按原实销单 SL-1 扣减 2 册")
        correction_payload = {
            "correction_no": "CR-1",
            "sale_no": "SL-1",
            "lines": [{"issue_id": issue, "batch_no": "B1", "quantity": 2}],
        }
        _, correction = api.request(
            "POST",
            "/api/consignment/corrections",
            correction_payload,
            expected_status=201,
        )
        assert correction["total_amount_cents"] == -2 * 120  # -240 分
        # 原实销记录保持 5 册不变。
        _, original = api.request(
            "GET", "/api/consignment/sales/SL-1", expected_status=200
        )
        assert original["lines"][0]["quantity"] == 5
        # 更正释放了可报售份额：净已售 3、可报售 5。
        _, st = api.request(
            "GET",
            f"/api/consignment/orders/CO-CONS/waybill-status",
            expected_status=200,
        )
        row = st["items"][0]
        assert row["gross_sold"] == 5 and row["corrected"] == 2
        assert row["net_sold"] == 3 and row["reportable"] == 5

        # 6. 寄售退回：一笔单混合未售 + 已售 --------------------------------
        banner("6. 寄售退回 RT-1：1 册未售（不动货款）+ 2 册已售（按原单价冲账）")
        return_payload = {
            "return_no": "RT-1",
            "waybill_no": waybill,
            "total_units": 3,  # 必须等于各行合计
            "lines": [
                {"kind": "unsold", "issue_id": issue, "batch_no": "B1", "quantity": 1},
                {
                    "kind": "sold",
                    "issue_id": issue,
                    "batch_no": "B1",
                    "quantity": 2,
                    "sale_no": "SL-1",  # 已售部分按同一门店/运单/期次/批次的原实销单列明
                },
            ],
        }
        _, cons_return = api.request(
            "POST", "/api/consignment/returns", return_payload, expected_status=201
        )
        assert cons_return["unsold_units"] == 1 and cons_return["sold_units"] == 2
        # 只有已售部分产生金额：-2 * 120 = -240；未售部分金额为 0。
        assert cons_return["total_amount_cents"] == -240

        # 更正与已售退回共同消耗原实销单可冲减册数（SL-1 报 5：已更正 2、已退回 2，剩 1）。
        status, body = api.request(
            "POST",
            "/api/consignment/returns",
            {
                "return_no": "RT-2",
                "waybill_no": waybill,
                "lines": [
                    {
                        "kind": "sold",
                        "issue_id": issue,
                        "batch_no": "B1",
                        "quantity": 2,
                        "sale_no": "SL-1",
                    }
                ],
            },
        )
        assert status == 409 and body["error"] == "sold_return_exceeds_sale"
        assert body["details"]["remaining_reversible"] == 1

        _, st = api.request(
            "GET",
            f"/api/consignment/orders/CO-CONS/waybill-status",
            expected_status=200,
        )
        row = st["items"][0]
        # 净已售 1（5-2 更正-2 已售退回）；已收回 3（1 未售+2 已售）；可报售 4。
        assert row["net_sold"] == 1 and row["recovered"] == 3
        assert row["net_sold"] + row["recovered"] <= row["shipped"]
        assert row["reportable"] == 4
        show("运单各期各批净已售/已收回/可报售", st["items"])

        # 7. 召回只登记实物、不冲账，且不能绕过寄售恒等式 --------------------
        banner("7. 召回 B1：仓库实物验收不冲货款，并受寄售运单恒等式约束")
        _, recall = api.request(
            "POST",
            "/api/recalls",
            {"issue_id": issue, "batch_no": "B1", "reason": "印刷批次错误"},
            expected_status=201,
        )
        recall_id = recall["recall_id"]
        # 当前可报售 4 册；试图经仓库实物入口收回 5 册会被寄售恒等式拦截。
        status, body = api.request(
            "POST",
            "/api/returns",
            {
                "return_no": "WRET-TOO-MUCH",
                "recall_id": recall_id,
                "waybill_no": waybill,
                "lines": [{"quantity": 5}],
            },
        )
        assert status == 409 and body["error"] == "return_exceeds_shipped"
        # 4 册实物可以收回（未售口径），且不产生任何货款条目。
        api.request(
            "POST",
            "/api/returns",
            {
                "return_no": "WRET-OK",
                "recall_id": recall_id,
                "waybill_no": waybill,
                "lines": [{"quantity": 4}],
            },
            expected_status=201,
        )
        _, pending = api.request(
            "GET", "/api/consignment/stores/ST-001/pending", expected_status=200
        )
        # 仓库实物退回不带金额：待结项仍只有 1 条实销、1 条更正、1 条已售退回。
        assert pending["pending_sale_lines"] == 1
        assert pending["pending_correction_lines"] == 1
        assert pending["pending_sold_return_lines"] == 1
        _, st = api.request(
            "GET",
            f"/api/consignment/orders/CO-CONS/waybill-status",
            expected_status=200,
        )
        row = st["items"][0]
        assert row["recall_returns"] == 4 and row["recovered"] == 7
        assert row["reportable"] == 0

        # 8. 按门店一次性结账 ------------------------------------------------
        banner("8. 结算单 ST-1：结清 ST-001 当时全部未结账项")
        settlement_payload = {"settlement_no": "ST-1", "store_code": "ST-001"}
        _, bill = api.request(
            "POST",
            "/api/consignment/settlements",
            settlement_payload,
            expected_status=201,
        )
        # 600（实销）- 240（更正）- 240（已售退回）= 120 分。
        assert bill["total_amount_cents"] == 120
        assert bill["entry_count"] == 3
        show(
            "账单明细（来源单号/册数/单价/金额）",
            [
                {
                    "source_type": e["source_type"],
                    "source_doc_no": e["source_doc_no"],
                    "quantity": e["quantity"],
                    "unit_price_cents": e["unit_price_cents"],
                    "amount_cents": e["amount_cents"],
                }
                for e in bill["entries"]
            ],
        )
        # 同号同门店重试返回同一账单；同号换门店冲突。
        status, replay_bill = api.request(
            "POST", "/api/consignment/settlements", settlement_payload
        )
        assert status == 200 and replay_bill["settlement_id"] == bill["settlement_id"]
        status, body = api.request(
            "POST",
            "/api/consignment/settlements",
            {"settlement_no": "ST-1", "store_code": "ST-OTHER"},
        )
        assert status == 409 and body["error"] == "settlement_store_conflict"

        # 没有待结项不出单，结算单号仍可留待以后使用。
        status, empty = api.request(
            "POST",
            "/api/consignment/settlements",
            {"settlement_no": "ST-EMPTY", "store_code": "ST-001"},
        )
        assert status == 200 and empty["created"] is False

        # 9. 账单生成后不改写；之后的更正进入后续账单（即使引用已结账实销）---
        banner("9. 结账后再更正已结过账的实销：由下一张账单体现")
        # SL-1 还剩 1 册可冲减（5 - 2 更正 - 2 已售退回）。
        api.request(
            "POST",
            "/api/consignment/corrections",
            {
                "correction_no": "CR-2",
                "sale_no": "SL-1",
                "lines": [{"issue_id": issue, "batch_no": "B1", "quantity": 1}],
            },
            expected_status=201,
        )
        _, next_bill = api.request(
            "POST",
            "/api/consignment/settlements",
            {"settlement_no": "ST-2", "store_code": "ST-001"},
            expected_status=201,
        )
        # 只有新的一条更正：-1 * 120 = -120（负合计账单）。
        assert next_bill["entry_count"] == 1
        assert next_bill["total_amount_cents"] == -120
        # 第一张账单保持不变。
        _, first_again = api.request(
            "GET", "/api/consignment/settlements/ST-1", expected_status=200
        )
        assert first_again["total_amount_cents"] == 120
        assert first_again["entry_count"] == 3

        # 10. 列表/查询接口 --------------------------------------------------
        banner("10. 查询：实销、更正、退回、账单与运单状态")
        _, sales = api.request("GET", "/api/consignment/sales", expected_status=200)
        _, corrections = api.request(
            "GET", "/api/consignment/corrections", expected_status=200
        )
        _, returns = api.request(
            "GET", "/api/consignment/returns", expected_status=200
        )
        _, bills = api.request(
            "GET", "/api/consignment/settlements", expected_status=200
        )
        print(
            f"实销 {sales['count']} 张、更正 {corrections['count']} 张、"
            f"寄售退回 {returns['count']} 张、结算单 {bills['count']} 张"
        )
        assert sales["count"] == 1 and corrections["count"] == 2
        assert returns["count"] == 1 and bills["count"] == 2

        print("\n寄售演示完成：所有断言通过 ✅")
    finally:
        stop_proc(proc, log_file)
        stop_proc(carrier_proc, carrier_log)


if __name__ == "__main__":
    main()
