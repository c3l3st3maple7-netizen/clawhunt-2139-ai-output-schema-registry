# AI 输出 JSON Schema 注册表 —— 版本、启用与功能绑定

功能路由只引用 `schema_id`，不引用版本号。注册表保存每个版本，同一租户同一 `schema_id`
只允许一个 `active` 版本；网关在调用时解析当前 `active` 版本，并把本次实际使用的
`schema_version` 固定写入调用日志，由此产生的草稿继承同一个版本——即使草稿审核期间又启用了
新版本。

* Python 3.11+ / FastAPI / SQLAlchemy 2 / Alembic / PostgreSQL 16（本地可用 SQLite 跑通）。
* 校验使用 `jsonschema` draft 2020-12：保存**之前**用元模式校验 schema 文档本身；下游再用该
  schema 校验模型输出。
* 配置与密钥只从环境变量读取；不引入任何向境外发送数据的第三方 SDK；不含真实个人信息、
  企业信息与客户名称。

## 快速开始

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt

export DATABASE_URL='sqlite:///./local.db'
export GATEWAY_SERVICE_CREDENTIALS='gateway:dev-token,console:admin-token:gateway_admin'
.venv/bin/python -m alembic upgrade head
.venv/bin/python -m uvicorn app.api:app --port 8002
# 交互式契约文档：http://127.0.0.1:8002/docs
```

第一个凭据（`gateway`）只读；第二个凭据被签发了 `gateway_admin` 角色，只有它可以写。
不带角色后缀的凭据一律只有只读的 `gateway_service` 角色。

```bash
H='-H X-Service-Name:console -H X-Service-Token:admin-token -H Content-Type:application/json'
curl -s $H localhost:8002/api/gw/schemas -d '{
  "org_id":"55555555-5555-4555-8555-555555555555",
  "site_id":"66666666-6666-4666-8666-666666666666",
  "schema_id":"ops.event_plan",
  "json_schema":{"type":"object","additionalProperties":false,
                 "required":["title","agenda"],
                 "properties":{"title":{"type":"string","minLength":2},
                               "agenda":{"type":"array","items":{"type":"string"}}}},
  "changelog":"first revision"}'
# 201 {"schema":{"schema_id":"ops.event_plan","version":1,"status":"draft",...},"diff":{...}}
```

## 版本状态流转

```
draft --activate--> active      （原 active 版本变为 retired）
```

`POST /api/gw/schemas` 先用 draft 2020-12 元模式校验文档，再以 `draft` 状态保存。schema 文档本身
非法返回 `400` 并带位置；请求缺字段返回 `400 REQUEST_INVALID` 并带字段路径。
`POST /api/gw/schemas/{schema_id}/versions/{version}/activate` 在**一个事务**内把当前
active 版本置为 retired、目标版本置为 active，并返回相对上一版本的必填字段增删摘要：

```json
{"schema_id":"ops.event_plan","version":2,"status":"active","retired_version":1,
 "diff":{"base_version":1,
         "required_added":["start_date","venue"],
         "required_removed":["agenda"],
         "required_unchanged":["title"],
         "properties_added":["start_date","venue"],
         "properties_removed":["agenda"],
         "required_added_nested":[],
         "required_removed_nested":["address.city"]}}
```

`schema_id` 是平台级目录键：`(schema_id, version)` 在整张表内唯一（与工单要求一致），行的
`org_id` 记录该键归属哪个租户；其他租户不能为它新增版本（409），也不能启用它（404）。

"同一 schema 只有一个 active"由数据库而不仅是服务代码保证：部分唯一索引
`uq_gw_output_schemas_one_active ON (schema_id) WHERE status = 'active'` 使第二条
active 行无法写入。服务先 flush 退役再启用，索引不会瞬间被违反；PostgreSQL 上再用
事务级 advisory lock（`pg_advisory_xact_lock(hashtext(org_id || ':' || schema_id))`）串行化
同一 schema 的并发启用，唯一索引冲突会重试，仍失败则返回 `409 ACTIVATION_CONFLICT`，
不会出现 500。

## 非法 schema 会在出错位置被拒绝

```
POST /api/gw/schemas  {"json_schema": {"type":"object",
                                       "properties":{"x":{"type":"not-a-type"}}}}
→ 400 SCHEMA_DEFINITION_INVALID
  {"errors":[{"path":"/properties/x/type","pointer":"$.properties.x.type",
              "validator":"anyOf","message":"'not-a-type' is not valid under any of the given schemas"}]}
```

拒绝时不写入任何数据。不是 JSON 对象的文档（数组、数字）同样以 `path: "/"` 拒绝；`required`
写错会给出 `/required`。请求字段刻意放宽类型，让这类文档进入校验器，而不是被请求解析变成
没有位置的解析错误。

## 调用日志与草稿

功能路由持有 `schema_id`。`POST /api/gw/calls {org_id, site_id, feature_code, schema_id,
gw_request_id}` 解析当前 active 版本，写入 `gw_call_log` 的 `schema_id` + `schema_version`，
并返回该 schema 供调用方校验模型输出。功能因此在下一次调用即生效，无需发版。

`POST /api/gw/calls/{gw_request_id}/drafts {payload}` 保存该次调用产生的草稿，`schema_version`
**直接复制调用日志**（不再解析当前 active 版本），并用pin住的那个版本校验 payload：

```json
{"draft_id":"…","gw_request_id":"gw-req-41","schema_id":"ops.event_plan",
 "schema_version":1,"status":"invalid",
 "errors":[{"path":"/agenda","pointer":"$.agenda","validator":"type",
            "message":"'not-a-list' is not a JSON array"}]}
```

不合规草稿仍以 `invalid` 保存（复核队列需要看到它），响应为
`422 DRAFT_SCHEMA_VIOLATION`，并列出全部错误位置。

| 方法 | 路径 | 权限 |
|---|---|---|
| POST | `/api/gw/schemas` | 被签发管理员角色（`gateway_admin`）的凭据 |
| POST | `/api/gw/schemas/{schema_id}/versions/{version}/activate?org_id=` | 管理员角色 |
| GET | `/api/gw/schemas?org_id=&schema_id=&status=` | 任意网关服务凭据 |
| POST | `/api/gw/calls` | 任意网关服务凭据 |
| GET | `/api/gw/calls/{gw_request_id}?org_id=` | 任意网关服务凭据 |
| POST | `/api/gw/calls/{gw_request_id}/drafts` | 任意网关服务凭据 |
| GET | `/api/gw/calls/{gw_request_id}/drafts` | 任意网关服务凭据 |
| GET | `/api/gw/drafts/{draft_id}` | 任意网关服务凭据 |

`GET /api/gw/schemas` 不传 `org_id` 时是跨租户的服务级视图（网关控制台）；传 `org_id`
则按租户过滤。

diff 在 `required_added`/`required_removed` 中报告顶层必填字段增删，并把对象属性内部的必填字段
以点路径放在 `required_added_nested`/`required_removed_nested`（如 `address.city`），避免对象内部
的改动在启用摘要里不可见；数组元素内部的 required 不展开（数组项的路径不是实例字段）。错误体统一为 `{"error": {"code", "message", "details"}}`，状态码为
`400`/`401`/`403`/`404`/`409`/`422`。

## 数据表

`gw_output_schemas`：`schema_id`、`version`（>= 1）、`json_schema`（JSONB）、`status`
（`draft`/`active`/`retired`）、`changelog`、`activated_at`，以及七个统一字段
（`id` UUID、`org_id`、`site_id`、`created_at`、`created_by`、`updated_at`、`deleted_at`），
唯一约束 `(schema_id, version)`，另有基于 `(schema_id)` 的 active 部分唯一索引。

`gw_call_log`：`gw_request_id`（唯一）、`feature_code`、`schema_id`、`schema_version`、
`outcome`，以及七个统一字段。

`gw_drafts`：`gw_request_id`（外键 → `gw_call_log.gw_request_id`）、`schema_id`、
`schema_version`、`payload`（JSONB）、`status`（`valid`/`invalid`）、`errors`（JSONB），
以及七个统一字段。

### 迁移

```
213900a1b2c3  gw_output_schemas + gw_call_log
213900a1b2c4  gw_drafts（草稿固化调用时的版本）
```

`alembic upgrade head`、`alembic downgrade base`、`alembic check` 都在测试与 CI 中执行；
另外把 PostgreSQL DDL 离线渲染后断言 `UUID`、`JSONB`、`TIMESTAMP WITH TIME ZONE`、
唯一约束与 active 部分索引。

## 验收标准与对应用例

| # | 验收标准 | 用例 |
|---|---|---|
| 1 | 不符合 draft 2020-12 元模式的 schema 返回 400 并指明位置 | `tests/test_metaschema.py::test_an_illegal_type_keyword_is_400_with_its_location`、`::test_a_broken_required_is_400_with_its_location`、`::test_a_schema_document_that_is_not_an_object_is_400_not_422`、`::test_a_scalar_schema_document_is_400_with_a_location` |
| 2 | 启用新版本后旧版本变为 retired，同一 schema_id 只有 1 个 active（数据库断言） | `tests/test_activation.py::test_activation_retires_the_previous_revision`（回读数据库行）、`::test_only_one_active_revision_can_exist_in_the_database`（部分索引拒绝第二条）、`::test_two_concurrent_activations_leave_one_active_revision`（真实 PG16，双线程） |
| 3 | 激活响应列出相对上一版新增与删除的必填字段 | `tests/test_activation.py::test_activation_reports_added_and_removed_required_fields`、`::test_first_activation_has_an_empty_diff` |
| 4 | 调用日志记录本次使用的 schema_version（集成测试） | `tests/test_call_log.py::test_a_call_resolves_the_active_revision_and_logs_it`、`::test_the_next_call_after_activation_uses_the_new_revision`、`tests/test_drafts.py::test_a_draft_keeps_the_revision_of_its_own_call_after_an_activation` |

## 验证结果

* 干净虚拟环境（`python3 -m venv`，只装 `requirements-dev.txt`）：**86 passed, 4 skipped**
  （原始日志 `docs/test-results.txt`）。跳过的是需要 `TEST_DATABASE_URL` 的 4 条 PostgreSQL 并发用例。
* 真实 **PostgreSQL 16.2**（本机启动服务器，`TEST_DATABASE_URL` 指向它）：
  `alembic upgrade head` → `alembic check` → `alembic downgrade base` → `alembic upgrade head`，
  随后 **90 passed, 0 failed**，含并发启用用例（`docs/pg16-test-results.txt`）。
* CI 定义在 `docs/ci.yml`：Python 3.11/3.12 的 SQLite 任务，以及 `pgvector/pgvector:pg16`
  服务容器跑同一套 Alembic 往返与 pytest（部署仓库中复制到 `.github/workflows/ci.yml` 即可启用）。
* 对抗性测试 `tests/test_adversarial.py` 覆盖：深层非法 `$defs`、错误 `type`、损坏的 `required`、
  非对象根、空请求体、嵌套必填字段 diff、重新启用与幂等、软删除版本（调用/启用/草稿/目录键）、
  可配置管理员角色下的 RBAC、租户隔离，以及 PostgreSQL 16 上 5 线程并发启用/新建（无 500，恰有 1 个 active）。
* `docs/openapi.json` 与服务实际返回的文档完全一致（`tests/test_openapi.py`），
  修改接口后执行 `python3 scripts/export_openapi.py` 重新生成。

## 环境变量

| 名称 | 默认值 | 含义 |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./poc.db` | 客户账号内的 PostgreSQL 16 |
| `GATEWAY_SERVICE_CREDENTIALS` | *（空）* | `name:token[:role;role]`；为空时所有调用返回 `401` |
| `GATEWAY_ADMIN_ROLES` | `gateway_admin` | 允许新建与启用版本的角​色 |

仓库内没有任何密钥、令牌或密码，部署信息也不从文件读取。pgvector 是平台统一约定，本单不存
向量，因此 schema 不需要该扩展，普通的 PostgreSQL 16 即可运行。

## 由其他工单负责的对接点

* **S2-IAM**：`app/api.py` 的 `require_admin` 与 `app/config.py` 的 `Settings.authenticate`
  是对接缝，替换为 `iam.check(actor, "gateway.schema.write", org_id)`。角色由凭据携带，
  不由调用方发送的请求头决定，客户端无法自我提权。
* **S5-GW-005（功能路由）**：负责 `feature_code → schema_id`；当前调用体同时携带两者，
  便于在该表落地前先集成。
* **S5-GW-027（草稿入队）**：从同一解析结果（`app/gateway.resolve_for_call`）取
  `schema_id` / `schema_version`。
* **管理控制台**是另一个工单，上述 API 即其契约。

## 设计取舍与边界

* 注册表条目必须是 JSON 对象。JSON Schema 也允许布尔 schema（`true`/`false`），本注册表以
  `400` 和位置拒绝——注册表自身的契约（标识、changelog、必填字段 diff）只对对象文档成立。
* 允许重新启用 `retired` 版本，这就是回滚方式；diff 始终相对上一个**编号**版本计算。
* 删除为软删除（`deleted_at`）；本单不提供删除版本的接口。
* payload 校验是结构性的（类型、必填、已声明 format）；"日期必须在未来"这类业务规则属于
  持有该 schema 的功能。

## 安全与可复现说明

* 仓库公开是**交付要求**（公开仓库、匿名可读）。仓库内只有虚构数据（`ops.event_plan`、
  `Hall B`、`alice@example.test`），没有真实个人或企业信息、客户名称与凭据；契约测试会扫描
  全部文本文件，检查平台令牌、GitHub 令牌、云密钥与真实邮箱域名。
* 生产密钥只存在于环境变量，不写入仓库、镜像或日志；快速开始里的示例令牌仅限本地，部署令牌必须是高熵密钥（32+ 随机字节）并按凭据轮换；服务不发起任何对外网络调用。
* 交付的提交哈希不可变；若评审期间推送修复，`main` 头会移动，请以交付正文中的固定提交为准。
* SQLite 只是本地便利：部分索引要求 SQLite >= 3.8（Python 3.11+ 自带的版本更高）。验收证据
  以 PostgreSQL 16 实跑为准。
* `requirements.txt` 为最低版本；`requirements-lock.txt` 固定干净环境实测的确切版本，便于逐字节复现；`pyproject.toml` 声明了包结构（也可 `pip install .`）。

## 不在本单范围

不调用模型、不做提示词、不做 UI、不做 schema 编辑器、不做跨租户共享 schema。
