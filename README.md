<img src="docs/hero.png" alt="Image Factory - 文生图服务参考实现" width="100%">

# Image Factory API

一个可直接部署的**文生图服务参考实现**：百炼 DashScope 异步出图、JWT 鉴权、MySQL 积分计费、预扣 / 结算 / 退款状态机、幂等重试与积分流水对账。

[![Python](https://img.shields.io/badge/python-3.9%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Tests](https://img.shields.io/badge/tests-pytest-0A9EDC?logo=pytest&logoColor=white)](#tests)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Provider](https://img.shields.io/badge/provider-DashScope-FF6A00)](https://help.aliyun.com/zh/model-studio/)

---

## 目录

- [项目简介](#intro)
- [功能特性](#features)
- [架构与业务流程](#architecture)
- [快速开始](#quickstart)
- [环境变量](#env)
- [接口文档](#api)
- [积分与计费](#billing)
- [数据库结构](#schema)
- [限制与错误码](#limits)
- [测试](#tests)
- [部署](#deploy)
- [安全说明](#security)
- [项目结构](#layout)
- [从旧版本迁移](#migration)
- [License](#license)

<a id="intro"></a>
## 1. 项目简介

Image Factory 是一个单进程 Python 服务（标准库 HTTP Server + PyMySQL），把 DashScope 的异步文生图能力包装成带账号、积分和画廊的完整 API。它适合作为：

- 自建 AI 生图站点的后端参考实现；
- 学习异步任务、积分账本、幂等与退款状态机的样例；
- 二次开发的基础骨架（替换 provider 即可接入其他模型）。

设计原则：

1. **账实一致**：每一次积分变化都在同一个 MySQL 事务里写入 `credits_log`，可用 SQL 对账。
2. **失败可退**：生成任务预扣积分，provider 失败、任务超时均自动退款，且条件更新保证只退一次。
3. **默认安全**：缺少密钥拒绝启动、管理接口常量时间比较、任务校验归属、CORS 白名单、请求体限长。
4. **可离线测试**：业务层依赖 Protocol，测试用内存 fake，不连数据库、不访问外网。

<a id="features"></a>
## 2. 功能特性

| 能力 | 说明 |
| --- | --- |
| 账号体系 | 注册、登录、JWT（HS256，含 `exp` / `iat` / `sub` / `tv`），改密或封禁可通过 `token_version` 一键失效 |
| 积分计费 | 注册赠送、每张图扣费、激活码充值、预扣/结算/退款、完整流水 |
| 异步出图 | `POST /api/generate` 预扣并创建 DashScope 任务，`GET /api/task` 轮询 |
| 幂等重试 | `Idempotency-Key` 请求头，重复请求返回原任务，不重复扣费 |
| 自动退款 | provider 明确失败立即退款；进程崩溃/客户端放弃的任务由后台 sweeper 超时退款 |
| 画廊 | 公开列表（不含用户名）、我的画廊、分页、按归属删除 |
| 图片转存（可选） | 配置 `IMAGE_ARCHIVE_DIR` 后把结果图下载到自有存储，避免签名 URL 过期 |
| 管理接口 | `X-Admin-Secret` 生成激活码，参数校验、失败限流、审计日志 |
| 可观测性 | 结构化访问日志（request_id、耗时、用户、状态码）、`/api/health` 数据库探活 |

<a id="architecture"></a>
## 3. 架构与业务流程

![一次生成请求的完整链路](docs/flow.png)

```mermaid
flowchart LR
  Client[客户端 / Web] -->|HTTP + Bearer JWT| API[imagefactory-api<br/>HTTP Server]
  API -->|事务 + 行锁| MySQL[(MySQL 8)]
  API -->|异步任务| DashScope[DashScope<br/>wanx2.1-t2i-turbo]
  API -.可选转存.-> Archive[(本地 / 对象存储镜像)]
  API -->|结构化日志| Logs[(stdout / pm2 / systemd)]
```

一次生成请求的关键时序：

```mermaid
sequenceDiagram
  autonumber
  participant C as Client
  participant A as imagefactory-api
  participant D as MySQL
  participant P as DashScope

  C->>A: POST /api/generate (prompt, size, Idempotency-Key)
  A->>A: 校验参数与限流
  A->>D: 事务: 条件扣分 + 插入 imgf_tasks(charged) + credits_log(-cost)
  D-->>A: 新余额
  A->>P: 创建异步任务
  P-->>A: provider task id
  A->>D: 保存 provider_task_id
  A-->>C: 200 {task_id, credits, status: pending}

  loop 轮询
    C->>A: GET /api/task?id=<task_id>
    A->>D: 校验任务归属
    A->>P: 查询任务
    alt SUCCEEDED
      A->>D: charged -> succeeded + credits_log(settle, delta=0)
      A-->>C: {status: done, url}
    else FAILED
      A->>D: charged -> refunded + credits_log(refund, +cost)
      A-->>C: {status: failed, refunded: true}
    else PENDING
      A-->>C: {status: pending}
    end
  end
```

任务状态机只有三条迁移路径，全部通过 `UPDATE ... WHERE status='charged'` 条件更新完成：

```
                  provider SUCCEEDED
charged ───────────────────────────────▶ succeeded
   │
   ├── provider FAILED / 创建失败 / 超时 ──▶ refunded（返还积分，写退款流水）
```

<a id="quickstart"></a>
## 4. 快速开始

### 4.1 环境要求

- Python **3.9+**（CI 覆盖 3.9 / 3.10 / 3.11 / 3.12）
- MySQL **8.0+**（InnoDB / utf8mb4）
- 一个可用的 DashScope（百炼）API Key

### 4.2 安装

```bash
git clone https://github.com/kylin-feng/imagefactory-api.git
cd imagefactory-api

python -m venv .venv
# Linux / macOS
source .venv/bin/activate
# Windows
# .venv\Scripts\activate

pip install -r requirements.txt
```

### 4.3 创建数据库与最小权限账号

```sql
CREATE DATABASE imagefactory DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'imagefactory'@'%' IDENTIFIED BY '请替换为强密码';
GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, INDEX, ALTER
  ON imagefactory.* TO 'imagefactory'@'%';
FLUSH PRIVILEGES;
```

> 生产环境建议由 DBA 预执行 `schema.sql`，然后设置 `DB_AUTO_MIGRATE=0`，应用账号只保留 DML 权限。
>
> MySQL 8 默认使用 `caching_sha2_password`；`requirements.txt` 中的 `pymysql[rsa]` 已包含 `cryptography`，可以直接完成认证。若改用 `mysql_native_password`，请按数据库团队的安全规范操作。

### 4.4 配置

```bash
cp .env.example .env

# .env 只接受字面值，不会执行命令替换；先在 shell 中生成，再写入文件
echo "JWT_SECRET=$(openssl rand -hex 32)" >> .env
echo "ADMIN_SECRET=$(openssl rand -hex 32)" >> .env
```

然后把真实的 `BAILIAN_API_KEY` 和 `DB_PASSWORD` 直接写进 `.env`：

```dotenv
BAILIAN_API_KEY=sk-你的真实Key
DB_PASSWORD=你的真实数据库密码
```

`.env.example` 中的密钥字段故意留空；原样复制而不填写会触发 fail-closed 校验，启动时列出缺失项并退出。

`server.py` 启动时会自动读取当前目录的 `.env`（已存在的环境变量优先，不会被覆盖）。`.env` 不支持 `${VAR}`、`$(...)` 等插值/命令替换。

### 4.5 启动

```bash
python server.py
# imagefactory-api 1.0.0 listening on http://127.0.0.1:8878 ...
```

首次启动会自动执行 `schema.sql`（`CREATE TABLE IF NOT EXISTS`），随后校验所有表、列与唯一索引是否存在；缺表/缺列/缺唯一键会明确报错退出，不会带病运行。

### 4.6 五分钟 curl 体验

```bash
BASE=http://127.0.0.1:8878

# 注册（返回 JWT）
TOKEN=$(curl -s -X POST "$BASE/api/register" \
  -H 'Content-Type: application/json' \
  -d '{"username":"alice","password":"secret1"}' | python -c 'import json,sys;print(json.load(sys.stdin)["token"])')

# 当前积分
curl -s "$BASE/api/me" -H "Authorization: Bearer $TOKEN"

# 生成一张图（预扣 3 积分）
curl -s -X POST "$BASE/api/generate" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-001' \
  -d '{"prompt":"a red panda astronaut, cinematic light","size":"1024*1024"}'

# 轮询任务
curl -s "$BASE/api/task?id=<返回的 task_id>" -H "Authorization: Bearer $TOKEN"

# 成功后保存到画廊
curl -s -X POST "$BASE/api/save-gallery" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"task_id":"<返回的 task_id>"}'
```

`Idempotency-Key` 可省略；带上后客户端超时重试不会重复扣费。

<a id="env"></a>
## 5. 环境变量

所有变量均可通过环境变量或 `.env` 提供。**默认 fail-closed**：缺少 `JWT_SECRET`、`ADMIN_SECRET`、`BAILIAN_API_KEY`、`DB_PASSWORD` 时进程直接退出，并列出全部缺失项。

### 5.1 服务与安全

| 变量 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `HOST` | 否 | `127.0.0.1` | 监听地址；容器内使用 `0.0.0.0` |
| `PORT` | 否 | `8878` | 监听端口 |
| `LOG_LEVEL` | 否 | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` / `CRITICAL` |
| `JWT_SECRET` | 是 | 无 | 至少 32 字符；泄露即等于所有用户可被冒充 |
| `ADMIN_SECRET` | 是 | 无 | 至少 32 且必须与 `JWT_SECRET` 不同 |
| `JWT_TTL_SECONDS` | 否 | `86400` | Token 有效期（60 ~ 30 天） |
| `ALLOWED_ORIGINS` | 否 | 空 | 逗号分隔的浏览器来源白名单；生产禁止 `*` |
| `TRUST_PROXY` | 否 | `0` | 为 `1` 时信任 `X-Forwarded-For` 最后一跳（由可信代理追加） |
| `MAX_BODY_BYTES` | 否 | `1048576` | JSON 请求体上限 |
| `MAX_WORKERS` | 否 | `32` | 并发连接数；HTTP keep-alive 关闭，响应后连接即回收；超出返回 503 `busy` |
| `SOCKET_TIMEOUT_SECONDS` | 否 | `15` | 空闲/慢客户端 socket 超时（5~300 秒） |
| `ALLOW_INSECURE_DEFAULTS` | 否 | `0` | 仅本地开发：允许示例密钥、root 数据库账号、`*` CORS。**禁止生产使用** |

### 5.2 MySQL

| 变量 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `DB_HOST` | 否 | `127.0.0.1` | 数据库地址 |
| `DB_PORT` | 否 | `3306` | 端口 |
| `DB_NAME` | 否 | `imagefactory` | 库名 |
| `DB_USER` | 否 | `imagefactory` | 生产禁止 `root` |
| `DB_PASSWORD` | 是 | 无 | 数据库密码 |
| `DB_CONNECT_TIMEOUT` | 否 | `5` | 连接超时秒数 |
| `DB_CONNECT_RETRIES` | 否 | `1` | 启动时连接重试次数（容器编排建议 30） |
| `DB_RETRY_DELAY` | 否 | `1.0` | 重试间隔秒数（0~60，必须为有限数值） |
| `DB_AUTO_MIGRATE` | 否 | `1` | `1` 启动时执行 `schema.sql`；`0` 仅校验，不要求 DDL 权限 |

### 5.3 计费与限流

| 变量 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `INIT_CREDITS` | 否 | `10` | 注册赠送积分（0~1000） |
| `GEN_COST` | 否 | `3` | 每张图预扣积分 |
| `GENERATE_LIMIT_PER_HOUR` | 否 | `20` | 每用户每小时受理的生成任务数 |
| `REGISTER_LIMIT_PER_HOUR` | 否 | `5` | 每 IP 每小时注册尝试数 |
| `LOGIN_MAX_FAILURES` | 否 | `5` | 每 IP+账号窗口内失败上限 |
| `LOGIN_WINDOW_SECONDS` | 否 | `900` | 登录失败计数窗口 |
| `REDEEM_LIMIT_PER_HOUR` | 否 | `10` | 每用户每小时兑换尝试数 |
| `ADMIN_MAX_FAILURES` | 否 | `5` | 每 IP 管理密钥失败上限 |
| `ADMIN_WINDOW_SECONDS` | 否 | `600` | 管理失败计数窗口 |
| `TASK_TIMEOUT_SECONDS` | 否 | `1800` | 超过该时长仍为 `charged` 的任务自动退款 |
| `SWEEP_INTERVAL_SECONDS` | 否 | `60` | sweeper 扫描间隔 |
| `POLL_LIMIT_PER_MINUTE` | 否 | `120` | 每用户任务查询频率 |

### 5.4 Provider 与图片存储

| 变量 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `BAILIAN_API_KEY` | 是 | 无 | DashScope API Key |
| `IMAGE_MODEL` | 否 | `wanx2.1-t2i-turbo` | 模型名 |
| `BAILIAN_URL` | 否 | 官方异步创建地址 | 仅私有化/代理场景覆盖 |
| `BAILIAN_QUERY_URL` | 否 | 官方任务查询地址 | 任务查询地址；结尾 `/` 可省略，启动时会自动补上；必须 HTTPS |
| `BAILIAN_ALLOWED_HOSTS` | 否 | `dashscope.aliyuncs.com` | 允许的 provider 主机，逗号分隔；私有代理需显式配置；不跟随任何重定向 |
| `IMAGE_ARCHIVE_DIR` | 否 | 空 | 结果图转存目录；启用后服务端下载并返回自有 URL |
| `PUBLIC_BASE_URL` | 条件 | 空 | 启用转存时必填，用于拼接 `/images/<sha>.<ext>` |
| `PUBLIC_GALLERY` | 否 | `1` | 是否允许未登录浏览公开画廊（不含用户名） |

<a id="api"></a>
## 6. 接口文档

- 基础路径：`http://<host>:<port>`
- 请求/响应均为 JSON（`Content-Type: application/json`），图片接口除外
- 鉴权：`Authorization: Bearer <JWT>`
- 管理鉴权：`X-Admin-Secret: <ADMIN_SECRET>`
- 所有 API 响应（含 400/413/503 busy）带 `X-Request-Id`、`X-Content-Type-Options: nosniff`；`/api` 响应带 `Cache-Control: no-store`
- 错误格式：

```json
{"error": "人类可读信息", "code": "stable_machine_code"}
```

### 6.1 接口总览

| 方法 | 路径 | 鉴权 | 说明 |
| --- | --- | --- | --- |
| `GET` | `/` | 无 | 存活文本 `imagefactory-api ok` |
| `GET` | `/api/health` | 无 | 数据库探活；正常 `200`，异常 `503` |
| `POST` | `/api/register` | 无 | 注册并领取初始积分 |
| `POST` | `/api/login` | 无 | 登录换取 JWT |
| `GET` | `/api/me` | Bearer | 当前用户与积分 |
| `POST` | `/api/redeem` | Bearer | 激活码充值 |
| `POST` | `/api/generate` | Bearer | 预扣积分并创建生成任务 |
| `GET` | `/api/task?id=` | Bearer | 查询任务（仅本人） |
| `GET` | `/api/gallery` | 可选 | 公开画廊；`mine=1` 需登录 |
| `POST` | `/api/save-gallery` | Bearer | 把已成功任务保存到画廊 |
| `DELETE` | `/api/gallery?id=` | Bearer | 删除自己的画廊记录 |
| `GET` | `/images/<name>` | 无 | 转存图片（仅启用 archive 时） |
| `POST` | `/api/admin/create-code` | `X-Admin-Secret` | 批量生成激活码 |

### 6.2 账号

**注册** `POST /api/register`

```json
{"username": "alice", "password": "secret1"}
```

- 用户名 2~32 位，允许字母、数字、汉字、`_`、`.`、`-`
- 密码 6~72 **字节**（bcrypt 上限；约 24 个汉字）
- 成功 `200`：`{"token":"...","username":"alice","credits":10}`
- 失败：`400 invalid_username` / `400 invalid_password` / `409 username_taken` / `429 rate_limited`

**登录** `POST /api/login`，请求同上，成功返回同样的 `token` / `credits`。连续失败按 IP+账号限流，成功登录会重置计数。

**当前用户** `GET /api/me`

```json
{"username": "alice", "credits": 7}
```

- 缺失/过期/`token_version` 不匹配：`401`，`code` 分别可能是 `unauthorized` / `token_expired` / `token_revoked`。

### 6.3 生成与查询

**创建生成任务** `POST /api/generate`

```http
Authorization: Bearer <token>
Content-Type: application/json
Idempotency-Key: order-2026-0001   # 可选，1~64 位 [A-Za-z0-9_.:-]
```

```json
{"prompt": "a red panda astronaut", "size": "1024*1024", "template": "photo"}
```

| 字段 | 必填 | 约束 |
| --- | --- | --- |
| `prompt` | 是 | 1~800 字符 |
| `size` | 否 | `1024*1024`（默认）/ `720*1280` / `1280*720`，其他值直接 400 |
| `template` | 否 | ≤64 字符，随任务保存并回显 |

成功 `200`：

```json
{
  "task_id": "5f2c...e1",
  "credits": 7,
  "prompt": "a red panda astronaut",
  "template": "photo",
  "status": "pending"
}
```

- 余额不足：`402 {"code":"no_credits"}`，不创建任务、不消耗生成配额
- 限流：`429`，带 `Retry-After`
- 相同 `Idempotency-Key` 重试：返回原 `task_id`，`"idempotent": true`，不会二次扣费
- provider 创建失败：`502 {"code":"provider_error"}`，积分已自动退回

**查询任务** `GET /api/task?id=<task_id>`

- `task_id` 为服务端生成的 32 位小写 hex；格式错误 `400`，非本人任务按 `404` 处理
- 响应：

```json
{"status": "pending", "task_id": "..."}
{"status": "done", "url": "https://...", "task_id": "..."}
{"status": "failed", "error": "生成失败，积分已退回", "task_id": "...", "refunded": true}
```

provider 暂时不可用时返回 `502 provider_error`，任务保持 `charged`，后续轮询可继续；只有 provider 明确 `FAILED/CANCELED` 或超时才退款。

### 6.4 激活码与计费

**兑换** `POST /api/redeem`

```json
{"code": "ABCD1234EF56"}
```

成功 `200`：

```json
{"ok": true, "message": "充值成功，获得 30 积分", "reason": "ok", "credits": 40}
```

失败 `400`，`reason` 为 `not_found` / `used` / `already_used` / `wrong_product`；每个用户每小时最多 10 次尝试。

**生成激活码** `POST /api/admin/create-code`

```http
X-Admin-Secret: <ADMIN_SECRET>
Content-Type: application/json
```

```json
{"batch": 5, "credits": 30}
```

- `batch` 1~50，`credits` 1~10000，默认 `1` / `30`
- 成功：`{"ok": true, "codes": ["..."]}`
- 密钥错误 `403`，连续失败按 IP 限流；管理接口不返回 CORS 头

### 6.5 画廊

**公开列表** `GET /api/gallery?limit=30&offset=0`

- `limit` 1~100（默认 30），`offset` 0~1000000
- 公开列表**不返回** `username`，只返回 `id`、`prompt`、`image_url`、`template`、`created_at`
- `PUBLIC_GALLERY=0` 时返回 `403 gallery_disabled`

**我的画廊** `GET /api/gallery?mine=1`，必须登录；返回项额外包含 `username`。

**保存** `POST /api/save-gallery`

```json
{"task_id": "5f2c...e1", "prompt": "可选的展示文案"}
```

- 必须传 `task_id`；服务端校验任务属于当前用户且状态为 `succeeded`
- `image_url` 由服务端从任务结果读取。若客户端传了不同的 `image_url`，返回 `400 image_url_mismatch`
- `prompt` 1~800 字符；成功返回 `{"ok": true, "id": 1}`

**删除** `DELETE /api/gallery?id=<id>`，只能删除自己的记录；不存在或非本人均为 `404`。

<a id="billing"></a>
## 7. 积分与计费

### 7.1 规则

| 事件 | 积分变化 | 流水 `reason` | 说明 |
| --- | --- | --- | --- |
| 注册 | `+INIT_CREDITS`（默认 10） | `register` | 与用户创建同事务；`INIT_CREDITS=0` 时不写流水 |
| 提交生成 | `-GEN_COST`（默认 3） | `generate` | 预扣，任务状态 `charged` |
| 生成成功 | `0` | `settle` | 仅记录结算，余额不变 |
| 生成失败/超时 | `+GEN_COST` | `refund` | `charged -> refunded` 条件更新，保证只退一次 |
| 激活码充值 | `+code.credits` | `redeem` | 同时写 `recharge_log` |

### 7.2 流水表 `credits_log`

| 字段 | 含义 |
| --- | --- |
| `username` | 用户 |
| `delta` | 本次变化，正数入账、负数出账 |
| `reason` | `register` / `generate` / `settle` / `refund` / `redeem` |
| `balance_after` | 本次变化后的余额（便于审计） |
| `product` | 业务线，当前固定 `imagefactory` |
| `task_id` | 关联生成任务；`(task_id, reason)` 唯一，防止重复退款 |
| `created_at` | UTC 时间 |

### 7.3 对账 SQL

```sql
-- 每个用户的账本余额 vs 用户表余额（新库应完全一致）
SELECT u.username, u.credits AS user_credits,
       COALESCE(SUM(l.delta), 0) AS ledger_credits
FROM users u
LEFT JOIN credits_log l ON l.username = u.username
GROUP BY u.username, u.credits
HAVING user_credits <> ledger_credits;

-- 每个任务的扣费/退款净额：succeeded/charged 应为 -cost，refunded 应为 0
SELECT t.task_id, t.status, t.cost,
       COALESCE(SUM(l.delta), 0) AS net_credits
FROM imgf_tasks t
LEFT JOIN credits_log l ON l.task_id = t.task_id
GROUP BY t.task_id, t.status, t.cost
HAVING net_credits <> CASE t.status WHEN 'refunded' THEN 0 ELSE -t.cost END;
```

### 7.4 为什么不会重复扣费 / 重复退款

- 扣费：`UPDATE users SET credits=credits-%s WHERE username=%s AND credits>=%s`，余额不足时 0 行更新。
- 退款：`UPDATE imgf_tasks SET status='refunded' WHERE task_id=%s AND status='charged'`，只有抢到状态迁移的请求才写退款流水。
- 幂等：`imgf_tasks` 上 `(username, idempotency_key)` 唯一索引；并发重复请求中失败的一方回滚扣费，再读取赢家任务返回。单实例内 API 还会对同 key 的“检查 + 预扣”窗口加锁，避免并发同 key 请求被限流误伤；跨实例的极端竞态可能返回 429，客户端重试同一 key 即可拿到原任务。
- 超时：后台 sweeper 每 60 秒扫描 `status='charged' AND created_at<=now-timeout`，逐个走同一条退款路径。

> 注意：如果 provider 在超时退款之后才完成，任务已退款，服务端不会再交付该图（`GET /api/task` 返回 `failed`）。这是“宁可退款、不重复扣费”的取舍，可在 `TASK_TIMEOUT_SECONDS` 调大窗口。

<a id="schema"></a>
## 8. 数据库结构

完整 DDL 见 [`schema.sql`](schema.sql)，启动时自动执行并校验。核心表：

| 表 | 用途 | 关键约束 |
| --- | --- | --- |
| `users` | 账号、余额、token 版本 | `username` 主键、`code` 唯一 |
| `activation_codes` | 激活码 | `code` 主键、`used_by` 条件更新 |
| `recharge_log` | 充值记录 | `code` 唯一，一码一条 |
| `credits_log` | 积分流水 | `(task_id, reason)` 唯一 |
| `imgf_tasks` | 生成任务状态机 | `provider_task_id` 唯一、`(username, idempotency_key)` 唯一 |
| `imgf_gallery` | 画廊 | 按用户/时间索引，`task_id` 关联任务 |

所有表使用 InnoDB + utf8mb4。当前实现不建外键，便于独立清理和历史数据迁移；归属校验在服务层完成。

<a id="limits"></a>
## 9. 限制与错误码

### 9.1 输入限制

| 项 | 限制 |
| --- | --- |
| `prompt` | ≤800 字符 |
| `template` | ≤64 字符 |
| 画廊 `prompt` | ≤800 字符 |
| `size` | 仅 `1024*1024` / `720*1280` / `1280*720` |
| 激活码 | 4~64 位大写字母/数字 |
| `task_id` | 32 位小写 hex |
| JSON 请求体 | ≤1 MiB（可配置） |
| 画廊分页 | `limit` ≤100 |
| 图片转存 | 仅 HTTPS + 阿里云域名，单图 ≤10 MiB |

### 9.2 错误码

| HTTP | `code` | 含义 |
| --- | --- | --- |
| 400 | `invalid_request` / `invalid_username` / `invalid_password` / `invalid_prompt` / `invalid_size` / `invalid_template` / `invalid_task_id` / `invalid_idempotency_key` / `invalid_code` / `invalid_pagination` / `invalid_batch` / `invalid_credits` / `invalid_id` / `invalid_json` / `invalid_content_length` / `incomplete_body` / `unsupported_transfer_encoding` / `image_url_mismatch` | 参数问题 |
| 401 | `unauthorized` / `invalid_token` / `token_expired` / `token_revoked` / `user_not_found` / `invalid_credentials` | 鉴权问题 |
| 402 | `no_credits` | 余额不足 |
| 403 | `forbidden` / `gallery_disabled` | 管理密钥错误 / 公开画廊关闭 |
| 404 | `not_found` / `task_not_found` / `gallery_not_found` | 资源不存在或无权访问 |
| 409 | `username_taken` / `task_not_succeeded` / `duplicate_task` / `duplicate_ledger` / `conflict` | 冲突（后两个为罕见内部一致性错误） |
| 413 | `payload_too_large` | 请求体过大 |
| 415 | `unsupported_media_type` | POST 非 `application/json` |
| 429 | `rate_limited` | 触发限流，响应带 `Retry-After` |
| 500 | `internal` | 未预期错误，响应不含堆栈 |
| 501 | `protocol_error` | 未实现的 HTTP 方法或协议级错误（仍返回 JSON） |
| 502 | `provider_error` | 上游图片服务失败（详情只写日志） |
| 503 | `db_unavailable` / `busy` | 数据库不可用 / 连接并发耗尽 |

<a id="tests"></a>
## 10. 测试

默认测试只覆盖可离线验证的纯逻辑与路由行为，使用内存 fake store / fake provider：

- 默认不连接 MySQL；`tests/test_mysql_integration.py` 在未设置 `IMGF_TEST_MYSQL=1` 时自动跳过
- 不访问 DashScope 或任何外网；HTTP 适配层测试只使用 127.0.0.1 临时端口
- 不需要 GPU
- 每个用例独立构造临时数据

```bash
pip install -r requirements-dev.txt
python -m pytest
```

`docs/generate_flow.py` 用 Pillow 重绘 `docs/flow.png`；Pillow 已列入 `requirements-dev.txt`，只在更新文档图片时需要。

测试布局：

| 文件 | 覆盖内容 |
| --- | --- |
| `tests/test_security.py` | JWT 签发/过期/篡改/`alg=none`、bcrypt 72 字节边界、用户名规则、常量时间比较 |
| `tests/test_config.py` | fail-closed 必填项、范围校验、CORS 白名单、`.env` 解析 |
| `tests/test_ratelimit.py` | 窗口、释放配额、并发上限、过期清理 |
| `tests/test_http.py` | 请求目标解析、`Content-Length`/请求体读取、JSON 内容类型、`X-Forwarded-For` 解析 |
| `tests/test_validation.py` | prompt/size/template、分页、激活码、图片 URL 白名单 |
| `tests/test_billing.py` | 注册赠送、预扣、余额不足、幂等并发、成功结算、失败/超时退款、兑换并发双花 |
| `tests/test_api.py` | 路由鉴权、归属校验、限流顺序、错误码、CORS、管理接口、画廊、图片转存 |
| `tests/test_provider.py` | DashScope 请求构造、URL 转义、失败映射、响应大小限制 |
| `tests/test_archive.py` | 内容寻址存储、格式识别、SSRF 白名单、路径穿越 |
| `tests/test_migration.py` | 旧库迁移脚本：不使用 `AFTER`、按 `REQUIRED_SCHEMA` 补列、唯一键条件创建、旧库 fixture 覆盖 |
| `tests/test_store_pure.py` | `schema.sql` 与运行时列/唯一索引清单一致性、SQL 拆分、UTC 归一化 |
| `tests/test_schema_check.py` | fake `information_schema` 验证大小写无关的列/索引检查与缺列报错 |
| `tests/test_http_server.py` | 真实 loopback HTTP 适配层：400/413/503 busy、公共响应头、keep-alive 关闭 |
| `tests/test_server.py` | 依赖装配、启动重试、sweeper 停止 |
| `tests/test_mysql_integration.py` | 仅在 `IMGF_TEST_MYSQL=1` 时运行：MySQL 8 建表/校验、并发兑换只成功一次 |

CI 见 [`.github/workflows/ci.yml`](.github/workflows/ci.yml)：离线矩阵在 Ubuntu 上对 Python 3.9~3.12 安装依赖、`compileall`、执行 `pytest`（包含 `tests/test_migration.py` 的旧库 fixture 检查）；另有 MySQL 8 service job，用 `pymysql[rsa]`（含 `cryptography`）验证真实 `caching_sha2_password` 认证、schema 自检和并发兑换。

<a id="deploy"></a>
## 11. 部署

### 11.1 Docker

```bash
docker build -t imagefactory-api .
docker run -d --name imagefactory-api \
  --env-file .env \
  -e HOST=0.0.0.0 \
  -p 8878:8878 \
  -v imagefactory-images:/data/images \
  imagefactory-api
```

- 容器内 `DB_HOST` 不能写 `127.0.0.1`，应指向 MySQL 服务名或宿主机地址
- 启用转存时设置 `IMAGE_ARCHIVE_DIR=/data/images` 与 `PUBLIC_BASE_URL`
- 若改用宿主机目录挂载（bind mount），请确保容器内 `app` 用户对该目录有写权限
- 健康检查请求 `/api/health`，数据库不可用时容器标记为 unhealthy

### 11.2 systemd

```ini
[Unit]
Description=Image Factory API
After=network.target mysql.service

[Service]
Type=simple
User=imagefactory
WorkingDirectory=/opt/imagefactory-api
EnvironmentFile=/opt/imagefactory-api/.env
ExecStart=/opt/imagefactory-api/.venv/bin/python server.py
Restart=on-failure
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

### 11.3 pm2

```bash
mkdir -p logs
pm2 start ecosystem.json
pm2 save
```

`ecosystem.json` 使用相对 `cwd` 与 `env_file`。由于限流器在进程内，**保持 `instances: 1`**；需要多实例时请把限流迁到 Redis 或数据库。

### 11.4 反向代理

生产环境必须由 Nginx/Caddy 终止 TLS，并只把应用绑定到 `127.0.0.1`：

```nginx
server {
    listen 443 ssl;
    server_name images.example.com;

    client_max_body_size 2m;

    location / {
        proxy_pass http://127.0.0.1:8878;
        proxy_set_header Host $host;
        # 用真实对端覆盖客户端可伪造的 X-Forwarded-For
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

启用代理后设置 `TRUST_PROXY=1`，并确保只有代理能访问应用端口。

<a id="security"></a>
## 12. 安全说明

- **密钥**：`JWT_SECRET` / `ADMIN_SECRET` / `BAILIAN_API_KEY` / `DB_PASSWORD` 只从环境变量读取；仓库不含真实密钥。`.env` 已被 `.gitignore` 忽略。
- **密码**：bcrypt（cost 12），长度按 UTF-8 字节校验 6~72，避免 bcrypt 5 的超长输入异常。
- **Token**：标准 HS256 JWT，校验 `exp`/`iat`/`sub`/`tv`；`alg` 固定 `HS256`，签名常量时间比较。修改 `users.token_version` 可使该用户所有旧 token 失效。
- **任务归属**：`/api/task` 与 `/api/save-gallery` 都校验任务属于当前用户；非本人按 404 处理，避免枚举。
- **画廊隐私**：公开列表不返回用户名；`mine=1` 必须登录；支持按归属删除。上线前请评估是否需要内容审核与保留期清理。
- **图片 URL**：只接受 HTTPS 且域名属于 `.aliyuncs.com` / `.aliyun.com` / `.alicdn.com`；转存下载禁止重定向到其他域名，降低 SSRF 风险。
- **Provider 凭据**：`BAILIAN_URL` / `BAILIAN_QUERY_URL` 必须是 HTTPS（标准 443 端口）且主机在 `BAILIAN_ALLOWED_HOSTS` 内；provider 请求拒绝任何 HTTP 重定向，避免 `Authorization` 被带到其他主机。
- **代理头**：`TRUST_PROXY=1` 时只取 `X-Forwarded-For` 最后一跳；Nginx 应使用 `$remote_addr` 覆盖该头，不能把客户端输入原样透传。
- **错误信息**：客户端只看到稳定错误码；provider 原始响应、SQL 异常、堆栈只写服务端日志。
- **CORS**：白名单来源；管理接口不返回 CORS 头；生产禁止 `ALLOWED_ORIGINS=*`。
- **数据库**：使用最小权限账号，禁止 `root`；生产建议 `DB_AUTO_MIGRATE=0`。
- **日志**：访问日志包含 request_id、方法、路径、状态、耗时、IP、用户；IP 为 `TRUST_PROXY=1` 时解析后的客户端地址（`X-Forwarded-For` 最后一跳），同时记录代理 `peer`；不记录密码、token、secret。

已知限制（按参考实现定位，部署前请评估）：

1. 注册仅按 IP 限流，没有邮箱验证/验证码，仍可能被批量注册薅赠送额度；重复用户名返回 `409` 会暴露账号是否存在。建议生产设置 `INIT_CREDITS=0` 或改为激活码开户。
2. 限流为单进程内存实现，重启清零、多实例不共享。
3. 画廊没有内容审核、举报和定时保留期清理。
4. 未内置 TLS、WAF、审计日志落盘；请依赖反向代理与日志采集。
5. 任务创建同步调用 provider（30 秒超时），高并发场景建议改为队列 + worker。

<a id="layout"></a>
## 13. 项目结构

```
imagefactory-api/
├── server.py                  # 入口：python server.py
├── imagefactory/
│   ├── api.py                 # 与 socket 无关的路由、鉴权、错误映射
│   ├── server.py              # HTTP 适配、线程池、日志、启动自检、sweeper
│   ├── config.py              # 环境变量解析与 fail-closed 校验
│   ├── security.py            # JWT、bcrypt、用户名/密码校验
│   ├── billing.py             # 账号、积分、兑换、退款状态机
│   ├── store.py               # MySQL 实现 + schema 自检
│   ├── ports.py               # Store / Tx / Provider Protocol
│   ├── models.py              # 数据记录
│   ├── provider.py            # DashScope 客户端
│   ├── archive.py             # 可选图片转存与 SSRF 防护
│   ├── ratelimit.py           # 线程安全滑动窗口限流
│   ├── validation.py          # 纯输入校验
│   └── http.py                # 请求解析与响应构造
├── schema.sql                 # 全新库全量 DDL（唯一事实来源）
├── migrations/                # 旧库升级用可重入条件 DDL 脚本
├── tests/                     # pytest；默认全离线，MySQL 集成用例按环境变量跳过
├── docs/                      # hero.png / flow.png 与流程图脚本
├── .env.example
├── requirements.txt
├── requirements-dev.txt
├── Dockerfile
├── ecosystem.json             # pm2 配置
├── .github/workflows/ci.yml
├── LICENSE
└── pytest.ini
```

<a id="migration"></a>
## 14. 从旧版本迁移

旧版 `server.py` 直接依赖外部 `kylin_auth` 表、token 格式不同、`/api/save-gallery` 信任客户端 URL。升级时请注意：

1. **全新库**：执行 [`schema.sql`](schema.sql)。
2. **已有旧库**：先备份，再执行 [`migrations/001_legacy_upgrade.sql`](migrations/001_legacy_upgrade.sql)。脚本可重复执行：通过 `information_schema` 判断列与唯一键是否已存在，缺失的 `credits` / `product` / `template` / `task_id` 等列由脚本按安全默认值补上；不使用 `AFTER`，因此不会因相邻列缺失而中断。主键、`users.username`、`users.password_hash` 等无法凭空生成的标识列若缺失，脚本会给出明确的列名并中止，需先从备份恢复或手工补列后重跑；唯一键建立前会先统计重复值，报错信息包含表与列，清洗后重跑即可。
3. **手工迁移步骤**（脚本使用临时存储过程做条件 DDL，MySQL 8.0+）：
   ```bash
   mysql -u root -p imagefactory < migrations/001_legacy_upgrade.sql
   # 若报 duplicate 错误：按错误信息清理重复行后，重新执行整份脚本
   # 若报 missing required column：从备份恢复该列或手工补列后，重新执行整份脚本
   ```
   脚本结束会删除临时存储过程；执行账号需要 `CREATE ROUTINE`、`ALTER`、`CREATE` 权限。
4. 迁移完成后设置 `DB_AUTO_MIGRATE=0` 启动，服务会只读校验 schema（含唯一索引）并在缺失时明确报错。
5. 旧 token 不兼容新校验（新增 `exp` / `tv`），发布后所有用户需要重新登录。
6. `/api/generate` 返回的 `task_id` 现在是服务端 32 位 hex，不再是 DashScope 原始任务号；客户端只需原样轮询。
7. `/api/save-gallery` 改为必须传 `task_id`，由服务端读取图片 URL；不再接受任意 `image_url`。
8. 旧画廊中指向 DashScope 签名 URL 的图片可能已过期；如需长期保存，请配置 `IMAGE_ARCHIVE_DIR`。

<a id="license"></a>
## 15. License

[MIT](LICENSE) © 2026 Image Factory contributors

欢迎提交 Issue / PR。请勿在仓库中提交真实密钥、数据库凭据或用户数据。