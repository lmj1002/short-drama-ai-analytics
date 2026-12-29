# Go API Gateway · 海外短剧数据 Agent

给 `project_a/`（Python LangGraph Agent）套的一层对外 HTTP 网关：**鉴权 + 限流 + 审计 + 协议转换**。

```
curl / 前端
   ↓
Go Gateway :8080            ← 本目录：X-API-Key、令牌桶、审计日志
   ↓
Python Agent Service :8001  ← project_a/service：FastAPI + LangGraph checkpointer
   ↓
MySQL mock_shortdrama
```

## 前端工作台

前端直接嵌入 Go 二进制，启动 Gateway 后打开 **http://127.0.0.1:8080/**。
无需 Node.js、npm install、额外前端服务或 CORS 配置。

- **连接设置**：输入 `.env.gateway` 的 `GATEWAY_API_KEYS` 中任意一个 Key。
  Key 只保存在当前标签页的 `sessionStorage`，不内置到源码、不进入历史或导出。
  健康探测不需要 Key；Key 在首次查询时验证。非本机部署须使用 HTTPS。
- **数据问答**：输入问题或点击推荐问题填入；Enter 发送、Shift + Enter 换行。
  查询走现有 `POST /api/v1/query`，不是模拟接口。
- **多轮澄清**：点击 Agent 返回的选项或输入补充回答，通过
  `/api/v1/query/{thread_id}/resume` 继续同一线程。
  已完成的分析不会继承上下文；下一次提问会新建线程。
- **结果**：解读、指标卡、数据明细、简单对比图、质量警告、请求 ID，
  以及可选 Langfuse Trace。`NULL` 显示为 `—`，不冒充 0；不擅自假定金额币种。
- **历史与导出**：最近 30 条分析存于此浏览器的 `localStorage`，可恢复待澄清会话、
  复制答案、导出公开响应 JSON。历史包含问题与查询结果；共享设备请清空历史和 Key。
  清空本地历史不删除服务端 checkpointer。
- **演示模式**：连接设置中主动开启，无需 Key、不调用查询接口，所有结果明确标为
  预设示例。演示线程不会发送到真实 Agent。
- **真实状态**：右侧显示 Gateway / MySQL / checkpointer / 模型状态与数据锚定日。
  “今天 / 这周”按锚定日解析，不是电脑当前日期。
- **等待与异常**：使用 SSE 流式响应，能显示「理解问题 / 生成查询 / 执行查询 / 撰写结论」
  等当前阶段。页面最多等待 120 秒，可停止等待（会中止 fetch，但不保证取消服务端执行）；
  查询/续跑绝不自动重试。网关未开流时的 401 / 429 / 404 / 409 / 502 有明确提示。

若 8080 已被其他服务占用，使用环境变量换端口（不用修改 `.env.gateway`）：

```powershell
cd gateway
go build -o bin\gateway.exe .\cmd\server
$env:GATEWAY_ADDR = '127.0.0.1:8081'
.\bin\gateway.exe
# 打开 http://127.0.0.1:8081/
```

静态资源在 `internal/webui/assets/`；使用 `go:embed` 发布，修改后重新构建并重启 Gateway。
页面及白名单静态资源不鉴权，所有查询仍受原鉴权、限流与 API 审计保护。
前端只接受 HTTP(S) Trace 链接，不将 Agent 文本当作 HTML，页面带同源 CSP。

## 启动

```powershell
# 0. 依赖：MySQL 已起（本机 docker 容器 mysql57，Docker Desktop 需在运行）
#    在仓库根目录执行；两份配置由模板复制而来：
Copy-Item .env.example .env
Copy-Item gateway\.env.example gateway\.env.gateway
cd short-drama-ai-analytics

# 1. 起 Agent 服务（端口 8001）；.venv312 需是 Windows 上新建的环境
.venv312\Scripts\python.exe -m project_a.service --port 8001

# 2. 另开一个 PowerShell，起 Gateway（端口 8080）
cd gateway
go run .\cmd\server                      # 读 .env.gateway
```

> ⚠️ Gateway 需要 Go 1.22+（`go.mod` 声明）；先 `go version` 确认，低于 1.22 需升级 Go 工具链。
> Python 侧需先在 Windows 上建好 `.venv312` 并安装 `requirements.txt`（见根 README「快速开始」）。

配置在 `.env.gateway`（模板 `.env.example`；不提交，含 key）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `GATEWAY_ADDR` | `:8080` | 监听地址 |
| `AGENT_BASE_URL` | `http://127.0.0.1:8001` | Agent 服务地址 |
| `AGENT_TIMEOUT_SEC` | `90` | 上游超时；真实查询 8–40s |
| `GATEWAY_API_KEYS` | — | 逗号分隔；**必填** |
| `RATE_PER_SECOND` | `1` | 每个 Key 的令牌补充速率 |
| `RATE_BURST` | `5` | 每个 Key 的桶容量 |

## 一条 curl 走通（含澄清）

「这周表现最好的十部剧」没有说指标也没说排序，Agent 会追问两轮：

```powershell
$KEY = 'dev-local-key-change-me'

# 1. 提问 → need_clarification（第 1 轮：问指标）
curl.exe -s -X POST http://127.0.0.1:8080/api/v1/query `
  -H "X-API-Key: $KEY" -H 'Content-Type: application/json' `
  -d '{"question":"这周表现最好的十部剧是哪些？","user_id":"u-1001"}'
# → {"thread_id":"http-…","status":"need_clarification",
#    "clarification":{"question":"问题里没有明确的指标…","options":["roi","ctr",…],"round":1},
#    "metrics":[],"warnings":[],"request_id":"…"}

# 2. 回答 → 第 2 轮（问「前十」按什么排）
curl.exe -s -X POST http://127.0.0.1:8080/api/v1/query/<thread_id>/resume `
  -H "X-API-Key: $KEY" -H 'Content-Type: application/json' `
  -d '{"answer":"ctr"}'

# 3. 再答一次 → completed
curl.exe -s -X POST http://127.0.0.1:8080/api/v1/query/<thread_id>/resume `
  -H "X-API-Key: $KEY" -H 'Content-Type: application/json' `
  -d '{"answer":"按点击率（投放效率）"}'
```

## 接口

### `POST /api/v1/query`

请求：`{"question": "...", "user_id": "可选"}`

响应（**统一 200**，前端按 `status` 分支）：

```json
{
  "thread_id": "http-…",
  "status": "completed | need_clarification | failed",
  "final_answer": "…",
  "clarification": {"question": "…", "options": ["…"], "round": 1},
  "metrics": [{"metric_key": "ctr", "metric_name": "剧级点击率", "current": null,
               "reason": "tabular_result", "details": [ … ]}],
  "warnings": [],
  "trace_url": "http://localhost:3030/project/…/traces/…",
  "request_id": "…"
}
```

`trace_url` 仅在 Langfuse 已启动（可自建实例，`.env` 里配 `LANGFUSE_HOST` / key）且配了 key 时非空；没启动时为 `null`。

### `POST /api/v1/query/{thread_id}/resume`

请求：`{"answer": "..."}`，响应同上。thread 状态由 LangGraph checkpointer 持久化，**Agent 重启后可继续**。

| 情况 | 状态码 | `error.code` |
|---|---|---|
| thread 不存在 | 404 | `thread_not_found` |
| 会话已结束 / 没有待回答的澄清（含重复 resume） | 409 | `not_awaiting_clarification` |
| Agent 服务不可达 | 502 | `agent_unreachable` |

### `GET /api/v1/query/{thread_id}` — 对账

只读，不推进图。返回该 thread 的最后快照，形状与 `/query` 响应一致
（`status` / `final_answer` / `metrics` / `clarification`）。
SSE 断线后客户端用它确认服务端最终状态，不必重跑。

### SSE 流（`Accept: text/event-stream`）

`POST /query` 与 `/resume` 按 `Accept` 协商：带 `text/event-stream` → 开流，
否则 → 上面描述的整包 JSON（默认，一字未改）。

**一条流 = 图往前走一步。** 流必定以 `clarification` / `final` / `error` 三个终态之一收尾，
然后关闭。澄清时**关流**；用户回答通过新的 `/resume` 请求发起**下一条流**（靠 `thread_id` 关联）。

帧格式：

| event | data | 终态 |
|---|---|---|
| `meta` | `{thread_id, status:"running"}` | 否 |
| `progress` | `{seq, node, phase, elapsed_ms}` | 否 |
| `clarification` | `{thread_id, question, options, round}` | **是** |
| `final` | 与整包响应的 `status`/`final_answer`/`metrics`/… 相同 | **是** |
| `error` | `{code, message}` | **是** |
| `: ping` | 注释行；15s 无事件时发 | 否 |

```powershell
$KEY = 'dev-local-key-change-me'
curl.exe -N -X POST http://127.0.0.1:8080/api/v1/query `
  -H "X-API-Key: $KEY" -H "Accept: text/event-stream" -H 'Content-Type: application/json' `
  -d '{"question":"这周表现最好的十部剧是哪些？"}'
# event: meta / event: progress ×N / event: clarification（第 1 轮）
```

**关键约定**：
- 鉴权/限流/会话错误在**开流前**发生，仍回普通 JSON（401/429/404/409），
  不会先发一个 200 的空流 —— 前端依赖这些状态码分支。
- `final` 帧不含 `usage`（token 只进审计）。
- 上游中途断开时，网关补一帧 `error{code:"stream_interrupted"}`，不无声断流。
- 客户端断线 → 审计记 `status=client_disconnected`；在跑的 LLM 调用不会被打断，
  它会在下一个节点边界退出。

前端工作台已使用 SSE（`fetch` + `ReadableStream`，因为原生 `EventSource` 不能设
`X-API-Key` 头，也无法 POST）。进度节点实时显示在当前阶段。

### `GET /api/v1/health`

不鉴权（部署探针用）。真实探测：Agent 的 MySQL 连接、checkpointer、模型配置。

```json
{"status":"ok","gateway":"ok",
 "components":{
   "mysql":{"status":"ok","latency_ms":28,"database":"mock_shortdrama"},
   "checkpointer":{"status":"ok","kind":"sqlite","latency_ms":1},
   "model":{"status":"ok","name":"deepseek-flash","anchor_date":"2026-09-16"}}}
```

任一组 `down` → 整体 `degraded` + HTTP 503。已实测：停掉 MySQL 连接后立刻变 `degraded`。

## 安全与治理

| 中间件 | 行为 |
|---|---|
| 鉴权 | `X-API-Key` 头，常量时间比较；缺失/错误 → 401 |
| 限流 | 每个 Key 一个令牌桶，惰性补充；超限 → 429 + `Retry-After` |
| 审计 | 每请求一行 JSON（stdout）：`trace_id`、`api_key`（SHA-256 前 12 位，不落明文）、`question`（截 200 字）、`status`、`http_status`、`latency_ms`、`llm_calls`、`total_tokens`、`error_code` |

响应里**不含** token 用量与完整 SQL：前者只进审计，后者只进 Langfuse 与审计。

## 工程约定

- module：`github.com/song/shortdrama-gateway`
- 路由：标准库 `net/http` + `ServeMux`（Go 1.22 method 模式），零第三方依赖
- 日志：`log/slog`（JSON handler）
- 中间件顺序：`audit → auth → ratelimit → handler`

```
gateway/
├── cmd/server/main.go        入口
├── internal/
│   ├── api/                 路由 + handler + 测试
│   ├── agentclient/         调 Python Agent 的类型化客户端
│   ├── auth/                API Key
│   ├── ratelimit/           令牌桶 + 测试
│   ├── audit/               审计日志中间件
│   ├── config/              env + .env 加载
│   └── webui/               嵌入式前端工作台 + 静态资源 + 测试
└── .env.gateway             本地配置（不提交）
```

## 验证

```powershell
cd gateway
go build ./...
go vet ./...
go test ./...          # auth / ratelimit / api / agentclient（含 SSE 帧解析）
node --test internal/webui/assets/core.test.mjs   # 可选：前端纯函数/接口契约测试
```

可选的浏览器回归：安装 Playwright 后，在 Gateway 已启动时运行
`node tests\browser-smoke.cjs`（默认 `http://127.0.0.1:8081`；可用 `FRAME_BASE_URL` 覆盖）。
`PLAYWRIGHT_MODULE` 可指定已有安装目录，`CHROME_PATH` 可指定本机 Chrome。
默认拦截所有查询请求，用固定测试数据验证多轮澄清、历史恢复、导出、错误分支、
取消等待、XSS 防护、演示模式、移动端和断线对账，不调用模型。
只需 `playwright-core`（不必下载 Chromium，用系统 Chrome）：

```powershell
npm i playwright-core --prefix "$env:TEMP\pw"      # 装到仓库外（临时目录），不污染仓库
$env:PLAYWRIGHT_MODULE = "$env:TEMP\pw\node_modules\playwright-core"
$env:CHROME_PATH = "C:\Program Files\Google\Chrome\Application\chrome.exe"
node tests\browser-smoke.cjs
```

**仅**显式设置 `FRAME_LIVE_CHECK=1` 时，额外使用本地 Key 发起一次真实只读查询（会调用模型）。

Python 侧未改动 `project_a/agent/` 任何文件；`--replay` 评测仍为
`sql_execution_accuracy=1.0 / result_accuracy=1.0 / clarification_accuracy=1.0 / hallucination_rate=0.0`。

## 下一步（未做）

- [ ] 审计日志落表（当前 stdout）
- [ ] 调用方用户身份（当前 `user_id` 由调用方自报，未与 key 绑定）
- [ ] nginx / 云 LB 实机验证（响应头 `X-Accel-Buffering: no` 已发，本机无 nginx 未实测）
