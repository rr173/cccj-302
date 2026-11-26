# 刊物发行规则：新版 / 旧版双 HTTP 接口

用 Python + FastAPI + SQLite 实现同一份发行规则。新版能编辑每个地区的原始选择
（`allow` 显式允许、`stop` 显式停止、`inherit` 沿用集团默认）；旧版只读取/回传每个地区
当前的实际布尔值和一个不透明编辑凭据，因此旧门店系统可以继续使用，而不会把“沿用默认”
意外改成显式设置，也不会覆盖读表后发生的不相交修改。

## 直接运行双客户端示例

```bash
python3 -m pip install -r requirements.txt   # 如环境尚未安装 FastAPI/Uvicorn
python3 example.py
```

`example.py` 只使用标准库作为 HTTP 客户端；它会：

1. 启动真实 Uvicorn 子进程并使用临时 SQLite 文件；
2. 旧端读取整份布尔表单；
3. 旧端只修改名称但暂不保存；
4. 新端把 `US` 的原始选择改成 `allow`；
5. 旧端回传整份表单，名称与新端的地区修改成功合写；
6. 修改集团 `US` 默认值，证明显式 `allow` 不受影响；
7. 停止并重启服务进程，证明凭据仍在 SQLite 中、可跨重启使用，且绑定原读取者/原刊物；
8. 演示旧端修改 `EU` 后，集团默认在读取后发生 `true -> false -> true`（变化后改回仍算变化），
   旧端整次保存收到 `409 save_conflict`；
9. 重新读表后，旧端的停止修改成功保存为显式 `stop`。

示例包含断言；看到 `演示完成：所有断言通过` 即表示全部流程符合预期。

## 启动服务并手动调用

```bash
python3 -m uvicorn app.main:app --reload --port 8000
```

默认数据库为项目根目录下的 `rules.db`；可用环境变量覆盖：

```bash
RULES_DB=/tmp/rules.db python3 -m uvicorn app.main:app --port 8000
```

打开交互式文档：<http://127.0.0.1:8000/docs>。

初始化种子数据：

- 刊物：`demo` / `示例周刊`
- 地区与默认值：`CN=true`、`US=false`、`EU=true`
- 刊物在三个地区初始均为 `inherit`

## HTTP API

### 新版：读取原始选择和实际值

```http
GET /api/v2/publications/demo
```

返回示例：

```json
{
  "id": "demo",
  "name": "示例周刊",
  "regions": {
    "US": {
      "display_name": "美国区",
      "raw_choice": "inherit",
      "effective_allowed": false,
      "source": "group_default",
      "default_allowed": false
    }
  }
}
```

修改名称和/或指定地区的原始选择：

```bash
curl -X PATCH http://127.0.0.1:8000/api/v2/publications/demo \
  -H 'Content-Type: application/json' \
  -d '{"name":"新名称","choices":{"US":"allow","EU":"inherit"}}'
```

也可以只改一个地区：

```bash
curl -X PUT \
  http://127.0.0.1:8000/api/v2/publications/demo/regions/US/choice \
  -H 'Content-Type: application/json' \
  -d '{"raw_choice":"allow"}'
```

### 旧版：布尔表单 + 不透明凭据

读取表单时必须提供读取者标识。演示中用 `X-Reader-Id` 表示；真实系统应从认证主体推导。

```bash
curl http://127.0.0.1:8000/api/v1/publications/demo/form \
  -H 'X-Reader-Id: store-001'
```

返回：

```json
{
  "credential": "secrets.token_urlsafe(32) 生成的不透明令牌",
  "publication_id": "demo",
  "reader_id": "store-001",
  "name": "示例周刊",
  "region_codes": ["CN", "EU", "US"],
  "regions": {"CN": true, "EU": true, "US": false}
}
```

旧端保存时总是回传完整表单：

```bash
curl -X POST http://127.0.0.1:8000/api/v1/publications/demo/save \
  -H 'Content-Type: application/json' \
  -H 'X-Reader-Id: store-001' \
  -d '{
    "credential":"...",
    "name":"门店改过的名称",
    "regions":{"CN":true,"EU":false,"US":false}
  }'
```

- 提交的地区集合必须与当前支持地区完全一致。
- 与读表单时的布尔值相同的地区视为旧端未改动：跳过，不写显式选择，也不覆盖并发修改。
- 布尔值发生变化的地区保存为显式 `allow`（`true`）或 `stop`（`false`）。
- 凭据只对哈希后的令牌、原刊物 ID、原读取者 ID 有效；令牌本身不落明文。
- 凭据和快照保存在 SQLite `edit_credentials` 表，因此跨进程/机器重启仍有效。

### 集团默认值

```http
GET /api/group/defaults
PUT /api/group/regions/EU/default
Content-Type: application/json

{"allowed": false}
```

每个地区默认值有单调修订号。集团只更新对应地区一行；刊物的显式 `allow/stop`
不依赖默认值，因此不会被默认值修改影响。

### 渠道查询

```http
GET /api/channel/publications/demo/rules
```

渠道侧只看当前实际布尔规则及来源：

```json
{
  "publication_id": "demo",
  "name": "示例周刊",
  "regions": {
    "US": {"allowed": true, "source": "explicit"},
    "EU": {"allowed": true, "source": "group_default"}
  }
}
```

## 冲突判定

数据库为名称、刊物地区原始选择、集团地区默认值分别维护单调修订号。编辑凭据保存读表单时的：

- 名称和名称修订号；
- 各地区实际布尔值；
- 各地区原始选择和原始选择修订号；
- 各地区默认值修订号。

保存时，先把提交布尔值/名称与凭据快照比较，找出“旧端实际改动”的字段。

对每个旧端实际改动的同名字段：

- **名称**：读表后名称修订号变化过 → `409 name_changed_after_read`。
- **地区原始选择**：读表后该地区原始选择修订号变化过 →
  `409 raw_choice_changed_after_read`。即使 `inherit -> allow -> inherit`
  最终值改回，修订号也不同，仍判冲突。
- **集团默认值**：如果读表时和现在都是 `inherit`，但默认值修订号变化过 →
  `409 group_default_changed_after_read`。默认值 `true -> false -> true`
  即使最终布尔值改回，也判冲突。

只要有一个旧端实际改动的字段冲突，整个保存事务回滚，不会写入本次表单中的任何修改。
旧端与新端改动不同字段时（例如旧端改名称、新端改 `US`），各自字段检查通过，修改一起保留。

冲突响应的 `details.conflicts` 给出每个冲突字段、所见值、提交值、当前值和修订号；
`details.current_form` 还会附带一个绑定同一读取者的新表单凭据，便于旧端重新读取/恢复。

成功保存后，同一凭据可安全重发相同表单；服务只推进本次实际写入字段的快照基线，
未改动地区仍保留最初读表时的修订号，因此之后第一次编辑该地区时仍能检测到读表后的变化。

## 门店补货订单、库存与模拟承运（新增）

在原有规则服务上新增：门店按**订单号**下单到指定收货地区，购买若干**不同刊物期次**
的正整数册数；仓库可补录各期库存、发货、撤单、查询订单与各期
**可订 / 预留 / 已发**册数。同一期库存由所有地区订单共用。

新增组件：

```text
carrier_server.py        # 仅用标准库的独立 HTTP 模拟承运服务（SQLite 持久化、可注入“响应丢失”）
app/orders_service.py    # 订单/库存/发货/撤单/恢复/按批次召回/退回的事务与并发规则
app/orders_api.py        # /api/orders、/api/issues、/api/recalls、/api/returns 等路由
app/carrier_client.py    # HTTP 承运网关 + 零配置内嵌承运（未设 CARRIER_BASE_URL 时）
app/recover.py           # python3 -m app.recover 命令行恢复入口
demo_orders.py           # 一键端到端演示（含承运确认后断响应、重启订单服务、恢复收尾）
demo_recall.py           # 一键演示：同一期两批货只召回其中一批（追缴/可发/退回）
tests/test_orders.py     # 订单/召回行为 + 并发 + 真实 HTTP 承运故障恢复测试
```

### 一键本地演示（推荐先跑）

```bash
python3 -m pip install -r requirements.txt
python3 demo_orders.py
```

脚本会在临时目录启动真实的承运子进程和 Uvicorn 订单服务子进程，自动断言：

- 下单整单校验、预留库存、同单号相同内容重放返回原订单、不同内容 `409`；
- 同一期库存跨地区共用、库存不足整单拒绝；
- 下单时发行规则校验、首次发货前复检并拦截停发刊物、拦截后不调用承运；
- 未受理发货可直接撤单释放预留；
- **承运确认发货后断开响应 → 订单服务保留预留并返回 `202` → 重启订单服务进程 →
  查询仍是 `accepted` 且库存未动 → 调恢复入口收尾 → 唯一运单、预留转已发、库存正确**；
- 重复恢复不二次动账、迟到撤单得到同一个已发结果；
- 重启承运服务后裁决与运单仍在；
- 承运先确认取消（响应再丢失）时，恢复后才释放预留。

看到 `演示完成：所有断言通过 ✅` 即全部符合预期。

### 按印刷批次召回 + 仓库退回（新增）

出版社发现同一期刊物里只有一批印错时，可以**按期次 + 批号**召回这一批，而同一期的
其他批次继续正常发货。

```bash
python3 demo_recall.py    # 同一期 B1=10、B2=5，只召回 B1 的完整演示
```

演示会断言：

- 同一期可分两批入库（`B1`、`B2`），也可继续无批号入库（旧仓库兼容）；
- **只召回 `B1` 时**：未锁定给已受理发货的 4 册立即进入隔离，`available` 只含健康库存；
  同期的 `B2` 仍可下单/发货；
- 已预留订单**不撤单**：健康库存够整单且原发行规则通过 → 正常发货（只用 `B2`）；
  健康库存不够 → `409 ship_blocked_by_recall`，预留保留等待补货或撤单；
- 已受理但承运结果未定的订单**不报成已发/可用**，`waybill_no` 仍为空；
  恢复后按实际批次 `B1` 追缴，唯一运单不变；
- 召回详情区分库内隔离册数、结果未定订单/册数、已发运单及应追缴/已退回册数；
- 退回单可分次登记，同号同内容重试不重复入账、异内容 `409`、
  累计超过该运单发出的召回批次数量 `409`；退回不重新变为可订、不抹掉原发货记录。

#### 数据模型与不变量

- `issue_batches(issue_id, batch_no)` 记录每个印批的入库册数与隔离册数；
  **不填批号的入库是无批号库存**（`batch_no IS NULL`），旧库照常可用。
- `issues.quarantined_units` 是该期全部隔离册数；对每期：
  `available = total - reserved - shipped - quarantined`（`available` 下限为 0，
  差额用 `uncovered_reserved_units` 报告被召回波及、健康库存已不够覆盖的预留需求）。
- `shipment_allocations` 在**首次受理发货**时冻结装箱：每行可跨多个批次，
  之后无论承运结果未明、重试恢复还是重启，**批次和册数都不会被改写**；
  `recalled` 标记按当前召回表计算，因此召回发生在受理之后也能看出来。
- `shipments` 保存已确认发出的运单与订单对应关系；`stock_movements` 的
  `idem_key` 仍保证每次动账恰好一次。
- 已受理发货的订单永远由**原承运结果**裁决：结果未知时既不报已发也不释放；
  确认取消后其中被召回的册数进入隔离；确认已发后按实际批次追缴，不重发、不换批。
- 召回按 `(issue_id, batch_no)` **幂等**，重复发起返回同一次召回（`200` + 同 `recall_id`）。
- 旧数据库在 `init_db` 时**原地迁移**：只补 `quarantined_units` / `batch_no` /
  `delta_quarantined` 列，历史已受理或已发的订单**不补猜批次**。

#### 接口用法

同一期分两批入库（`batch_no` 可选；不填即无批号库存）：

```bash
curl -s -X POST http://127.0.0.1:8000/api/issues/DEMO-W01/stock-in \
  -H 'Content-Type: application/json' -d '{"amount":10,"batch_no":"B1"}'
curl -s -X POST http://127.0.0.1:8000/api/issues/DEMO-W01/stock-in \
  -H 'Content-Type: application/json' -d '{"amount":5,"batch_no":"B2"}'
curl -s http://127.0.0.1:8000/api/issues/DEMO-W01/batches
```

发起召回（可按期次路径或统一入口；同一批重复发起返回同一次召回）：

```bash
curl -s -X POST http://127.0.0.1:8000/api/recalls \
  -H 'Content-Type: application/json' \
  -d '{"issue_id":"DEMO-W01","batch_no":"B1","reason":"印刷批次错误"}'

# 等价写法
curl -s -X POST http://127.0.0.1:8000/api/issues/DEMO-W01/recalls \
  -H 'Content-Type: application/json' -d '{"batch_no":"B1"}'
```

查询召回详情（区分隔离 / 结果未定订单 / 已发运单追缴与退回）：

```bash
curl -s http://127.0.0.1:8000/api/recalls            # 列表（?issue_id=&batch_no=）
curl -s http://127.0.0.1:8000/api/recalls/1          # 单次召回详情
```

详情结构（节选）：

```json
{
  "recall_id": 1,
  "issue_id": "DEMO-W01",
  "batch_no": "B1",
  "quarantined_units": 4,
  "affected_pending_orders": [
    {"order_no": "PO-PENDING", "status": "accepted",
     "quantity": 2, "carrier_result": "undetermined", "recalled_units": 2}
  ],
  "shipped_waybills": [
    {"order_no": "PO-SHIP", "waybill_no": "WB...", "status": "shipped",
     "recalled_units": 4, "units_to_recover": 4,
     "returned_units": 4, "outstanding_units": 0}
  ],
  "shipped_recalled_units": 6,
  "returned_units": 4,
  "outstanding_units": 2
}
```

仓库按运单登记退回（`return_no` 由仓库/客服指定，可分次）：

```bash
curl -s -X POST http://127.0.0.1:8000/api/returns \
  -H 'Content-Type: application/json' \
  -d '{"return_no":"RET-1","recall_id":1,"waybill_no":"WB...","lines":[{"quantity":3}]}'

# 也可用 order_no 代替运单号；单行可写 {"quantity":2}
# 同号同内容重试 -> 200 replayed=true；异内容 -> 409 return_content_conflict
# 累计超过该运单发出的召回批次数量 -> 409 return_exceeds_shipped
```

`POST /api/returns` 返回 `201` 首次入账、`200` 幂等重放；退回册数只记录在
`return_lines` / `shipment_allocations.returned_units`，**不会**回补 `available`，
原 `shipped` 与运单记录保持不变。

#### 召回相关并发约定

- 召回与受理发货、承运收尾、退回登记都在 `BEGIN IMMEDIATE` 事务内完成，
  隔离册数 = 该批总册数 - 已锁定给已受理/已发运单的册数，不会与动账互相矛盾。
- 召回与新订单并发时，新订单只可能拿到健康库存；隔离库存对任何地区的新单都不可见。
- 同一批重复并发召回只落一行（`UNIQUE(issue_id, batch_no)`），重复调用返回同一 `recall_id`。
- 承运结果未定时召回只统计“结果未定订单/册数”，不改变运单或库存已发账。

### 手动操作说明（两个终端 + curl）

```bash
python3 -m pip install -r requirements.txt

# 终端 1：启动独立模拟承运服务（状态写入 /tmp/carrier.db，重启不丢）
python3 carrier_server.py --host 127.0.0.1 --port 9100 --db /tmp/carrier.db

# 终端 2：启动订单/规则服务，指向承运服务
RULES_DB=/tmp/orders.db \
CARRIER_BASE_URL=http://127.0.0.1:9100 \
  python3 -m uvicorn app.main:app --port 8000
```

> 不设置 `CARRIER_BASE_URL` 时，订单服务使用同一个 SQLite 库里的内嵌承运实现，
> 发货/撤单同样立即得到裁决，便于快速试用和测试；但“响应丢失 + 进程重启”
> 演示需要使用上面的独立 HTTP 承运。

补录期次与库存（`demo` 刊物来自种子数据）：

```bash
curl -s -X POST http://127.0.0.1:8000/api/issues \
  -H 'Content-Type: application/json' \
  -d '{"id":"DEMO-W01","publication_id":"demo","label":"示例周刊2026第1期"}'

curl -s -X POST http://127.0.0.1:8000/api/issues/DEMO-W01/stock-in \
  -H 'Content-Type: application/json' -d '{"amount":10}'
```

下单（订单号由调用方指定；行内 `issue_id` 不可重复，`quantity` 必须正整数）：

```bash
curl -s -X POST http://127.0.0.1:8000/api/orders \
  -H 'Content-Type: application/json' \
  -d '{
    "order_no":"PO-2026-0001",
    "region_code":"CN",
    "lines":[{"issue_id":"DEMO-W01","quantity":3}]
  }'
# 201 新建；同单号+相同内容重放 -> 200 且响应体与首次完全一致（X-Idempotent-Replay: true）
# 同单号+不同内容 -> 409 order_content_conflict
```

查询：

```bash
curl -s http://127.0.0.1:8000/api/orders/PO-2026-0001      # 订单 + 每行 + 各期当前库存三量
curl -s http://127.0.0.1:8000/api/orders                   # 列表（?status=&region=）
curl -s http://127.0.0.1:8000/api/issues/DEMO-W01          # 该期 total/available/reserved/shipped
curl -s 'http://127.0.0.1:8000/api/issues/DEMO-W01/availability?region=CN'
```

发货、撤单：

```bash
curl -s -X POST http://127.0.0.1:8000/api/orders/PO-2026-0001/ship    # 首次会复检现行规则
curl -s -X POST http://127.0.0.1:8000/api/orders/PO-2026-0001/cancel
```

模拟“承运确认但响应丢失”，再重启订单服务并恢复：

```bash
# 让承运丢弃下一次 ship 的 HTTP 响应（裁决已落库）
curl -s -X POST http://127.0.0.1:9100/admin/faults \
  -H 'Content-Type: application/json' -d '{"drop_next_ship":1}'

curl -i -X POST http://127.0.0.1:8000/api/orders/PO-2026-0001/ship
# HTTP/1.1 202 Accepted，status=accepted，库存仍 reserved

# 承运侧其实已经确认并生成唯一运单：
curl -s http://127.0.0.1:9100/carrier/orders/PO-2026-0001

# 此时可 Ctrl-C 停掉订单服务，再用相同环境变量/RULES_DB 重启，然后：
curl -s -X POST http://127.0.0.1:8000/api/admin/recover
# 或只收尾一单：
curl -s -X POST http://127.0.0.1:8000/api/orders/PO-2026-0001/recover
# 或命令行：
python3 -m app.recover --base-url http://127.0.0.1:8000
```

承运服务自身也可以重启（同一个 `--db` 文件），裁决和运单不丢。
承运故障注入还支持 `{"drop_next_cancel":1}` 与 `{"drop_next":"ship","count":2}`。

### 订单状态与库存恒等式

每期库存四个账：`total_units`（累计补录）、`reserved_units`（预留中）、
`shipped_units`（最终已发）、`quarantined_units`（召回隔离），恒有：

```text
可订 available = total_units - reserved_units - shipped_units - quarantined_units
                     （available 下限为 0；被召回波及的预留需求另见
                      uncovered_reserved_units，四账本身均非负）
```

订单状态机：

```text
                 下单（每行有货 + 当地当前允许发行）
                            │
                            ▼
                        reserved
              直接撤单 ┌────┴────┐ 首次发货复检通过并冻结装箱批次
          (cancel_kind=direct)   │ （复检失败 -> 409 ship_blocked_by_rules，仍 reserved）
                            │   │ （健康批次不足 -> 409 ship_blocked_by_recall，仍 reserved）
                            ▼
                        accepted         承运结果未明（超时/断响应/查无结果）
                       ╱        ╲         → 停留在此，预留保留，返回 202
        承运确认 shipped      承运确认 canceled
                     ╲        ╱
                      ▼      ▼
                  shipped  canceled (cancel_kind=carrier)
                  reserved→shipped      reserved 释放；被召回批次转入隔离
                  唯一 waybill_no        不再报 shipped/available
                  冻结的实际批次可追缴
```

约定：

- **下单**在一个 `BEGIN IMMEDIATE` 事务内完成查重、内容比对、库存与规则校验、
  写单、写预留和库存流水；任一条件不满足整单回滚。
- **同单号幂等**：规范化内容（地区 + 按期次排序的行/册数）做 SHA-256；
  相同返回原订单（首次 `201`、重放 `200`，响应体一致），不同 `409 order_content_conflict`。
- **首次发货复检**现行发行规则（复用 `_load_state` 的实际布尔值），有刊物在收货地区
  不允许发行就返回 `409 ship_blocked_by_rules`，不调用承运；受理（进入 `accepted`）后
  不再因规则变化改判。
- **撤单分界**：`reserved` 可直接条件更新为 `canceled/direct` 并释放预留；
  `accepted` 后必须请求承运取消并按承运裁决收尾。
- **承运第一确认者胜**：承运侧用 `BEGIN IMMEDIATE` 保证 ship/cancel 谁先提交谁决定，
  重试返回同一结果与同一运单，迟到的竞争操作得到 `409` + 已决定结果；运单号全局唯一。
- **收尾恰好一次**：本地以 `UPDATE ... WHERE status='accepted'` 作为线性化点，
  只有影响行数为 1 的事务调整库存；`stock_movements.idem_key`
  （`{单号}:reserve|ship|direct_cancel|carrier_cancel:{期次}`）唯一约束兜底。
  重复/并发恢复、重复发货或撤单都不会多发或重复动账。
- **不确定不等于取消**：超时、连接被重置、`5xx` 只记录 `last_carrier_error`；
  `GET` 承运返回 `404` 时恢复流程会按本地意图幂等重发 ship/cancel，
  但在拿到承运的明确 `shipped/canceled` 前绝不释放或结转库存。

### 新增 HTTP 接口速查

主路径（同时提供 `/api/replenishment-orders`、`/api/store/...`、
`/api/warehouse/...` 等别名；请求字段兼容 `order_no/order_id`、
`region_code/region`、`lines/items`、`issue_id/issue`、`quantity/qty/copies` 等写法）：

| 方法与路径 | 作用 |
| --- | --- |
| `POST /api/issues`（`/api/warehouse/issues`） | 建立期次 `{id, publication_id, label}` |
| `GET /api/issues`（`/api/inventory`、`/api/stock` 等） | 各期可订/预留/已发/累计 |
| `GET /api/issues/{id}`、`GET /api/issues/{id}/availability?region=CN` | 单期库存（可带地区发行判定） |
| `POST /api/issues/{id}/stock-in` | 仓库补录库存 `{amount, batch_no?}`，支持 `Idempotency-Key` |
| `POST /api/warehouse/stock-in` | 同上，期次号放在 body |
| `GET /api/issues/{id}/batches` | 按期次的批次明细（含无批号库存行 `batch_no: null`） |
| `POST /api/recalls`、`POST /api/issues/{id}/recalls` | 按期次+批号召回；同批重复返回同一次召回 |
| `GET /api/recalls`、`GET /api/recalls/{recall_id}` | 召回列表 / 召回详情（隔离、结果未定、已发追缴与退回） |
| `POST /api/returns`、`GET /api/returns` | 仓库按召回+运单登记退回（可分次、幂等、封顶） |
| `GET /api/warehouse/movements` | 库存流水（恰好一次动账的审计记录） |
| `POST /api/orders`、`PUT /api/orders/{order_no}` | 下单/幂等重放 |
| `GET /api/orders/{order_no}`、`GET /api/orders` | 订单详情（含每行、冻结批次与各期四量）/列表 |
| `POST /api/orders/{no}/ship`（`/dispatch`、`/deliver`） | 首次复检 + 冻结装箱 + 受理发货；不确定时 `202`，召回后健康不足 `409 ship_blocked_by_recall` |
| `POST /api/orders/{no}/cancel` | 直接撤单或请求承运取消 |
| `POST /api/orders/{no}/recover`（`/reconcile`） | 单订单主动恢复 |
| `POST /api/admin/recover`（`/api/recover`、`/api/recovery`） | 扫描全部 `accepted` 订单收尾 |
| 承运：`POST /carrier/shipments`、`POST /carrier/cancellations`、`GET /carrier/orders/{no}` | 模拟承运 |
| 承运：`POST /admin/faults`、`GET /admin/orders` | 故障注入 / 运营查看 |

环境变量：`RULES_DB`（订单与规则同一个 SQLite 库）、
`CARRIER_BASE_URL`（设置后走 HTTP 模拟承运；不设则用内嵌承运）、
`CARRIER_TIMEOUT`、`ORDER_SERVICE_URL`（`python3 -m app.recover` 使用）。
承运进程另有 `--db/--port/--drop-ship/--drop-cancel` 与 `CARRIER_DB`。

## 测试

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q
```

当前测试覆盖：新旧不相交合写、未改动地区不物化/不覆盖、同地区原始选择冲突、
变化后改回仍冲突、名称冲突、默认值冲突、默认值变化但旧端未编辑时跳过、
显式设置不受默认值影响、完整表单校验、读取者/刊物绑定和凭据重复发送。

新增 `tests/test_orders.py` 另覆盖：期次库存与幂等补录、下单预留/重放/内容冲突、
重复期次行与正整数校验、库存不足整单拒绝、跨地区共用库存、下单与首次发货的规则拦截、
受理后停发不改判、直接撤单与承运裁决撤单、超时/查无结果不等于取消、
并发超卖恰好一单成功、并发同单号提交只预留一次、10 轮 ship/cancel 混战下
库存绝无半套结果，以及真实 HTTP 承运“确认后断响应” + 6 线程并发恢复只动账一次。

按批次召回相关测试另覆盖：分批入库与无批号兼容、召回只隔离未锁定库存、
同批重复召回返回同一次、预留订单用健康批次凑整单发货 / 健康不足保留预留、
承运结果未定不报已发、恢复后按实际批次追缴、承运取消后被召回册数转入隔离、
退回分次/幂等/异内容冲突/累计封顶、退回不回补可订、旧库原地迁移且不补猜批次、
召回与承运收尾/新下单并发时账目一致。

```bash
python3 -m pytest -q          # 原 15 个规则测试 + 订单/召回/承运测试
python3 demo_orders.py        # 含真实进程重启的端到端演示
python3 demo_recall.py        # 同期两批只召回一批：追缴/继续发货/退回
python3 example.py            # 原规则双客户端/重启/冲突演示，保持不变
```

## 目录

```text
app/
  database.py        # SQLite schema、连接、种子数据（含批次/召回/退回/承运裁决表）
  models.py          # Pydantic 请求模型
  service.py         # 规则、快照、字段级冲突与事务（未改原接口行为）
  main.py            # FastAPI 路由和错误响应（include 订单路由）
  orders_service.py  # 补货订单、库存、发货/撤单裁决、批次召回、退回、恢复
  orders_api.py      # 订单/库存/召回/退回/恢复 HTTP 路由与兼容别名
  carrier_client.py  # HTTP 承运网关 + 内嵌承运
  recover.py         # python3 -m app.recover 命令行恢复入口
carrier_server.py    # 可独立运行的标准库 HTTP 模拟承运服务
example.py           # 原规则示例
demo_orders.py       # 补货订单 + 断响应 + 重启恢复端到端演示
demo_recall.py       # 同期两批只召回一批：追缴/继续发货/退回演示
tests/               # 行为测试（规则 + 订单/召回并发 + 承运集成）
```
