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

## 测试

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q
```

当前测试覆盖：新旧不相交合写、未改动地区不物化/不覆盖、同地区原始选择冲突、
变化后改回仍冲突、名称冲突、默认值冲突、默认值变化但旧端未编辑时跳过、
显式设置不受默认值影响、完整表单校验、读取者/刊物绑定和凭据重复发送。

## 目录

```text
app/
  database.py   # SQLite schema、连接、种子数据
  models.py     # Pydantic 请求模型
  service.py    # 规则、快照、字段级冲突与事务
  main.py       # FastAPI 路由和错误响应
example.py      # 可直接运行的双客户端/重启/冲突示例
tests/          # 行为测试
```
