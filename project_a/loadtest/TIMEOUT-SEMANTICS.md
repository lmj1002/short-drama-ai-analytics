# 项目 A · 超时预算 / 断线 / 取消语义

> 代码位置：`gateway/internal/api/{sse.go,server.go}`、`gateway/internal/agentclient/client.go`、`project_a/service/{runtime.py,app.py}`、`project_a/agent/{config.py,db.py}`。

---

## 一、超时预算表（一层一层看）

| 层 | 常量 / 配置 | 默认值 | 作用范围与行为 |
|---|---|---|---|
| 前端 fetch（query / resume） | `app.js` `setTimeout(120000)` | **120s** | 到点 `AbortController.abort()` → `client_timeout`，页面提示「服务端可能仍在执行」 |
| 前端健康探测 | `app.js` `setTimeout(7000)` | **7s** | 只影响连接状态显示 |
| Gateway → Agent 健康检查 | `server.go` `context.WithTimeout(5s)` | **5s** | `/api/v1/health` 探测 |
| Gateway → Agent JSON 请求 | `AGENT_TIMEOUT_SEC`（`.env.gateway=120`，config 默认 90） | **90 / 120s** | `http.Client.Timeout`，覆盖整个请求到响应体读完；超时 → 502 |
| Gateway → Agent SSE：等响应头 | `agentclient.StreamResponseHeaderTimeout` | **15s** | 连上并拿到响应头；超时 → 502 `agent_unreachable` |
| Gateway → Agent SSE：总墙钟 | `streamWallClock` | **5min** | 传给上游请求的 ctx；到点 → `error` 帧 `stream_wall_clock`，审计 `http_error`（**不再误记 client_disconnected**） |
| Gateway → Agent SSE：连接空闲 | `IdleConnTimeout` | 90s | Transport 级连接回收（不是请求超时） |
| Gateway HTTP Server | `ReadHeaderTimeout` 5s / `IdleTimeout` 120s / 不设 `WriteTimeout` | — | 不设 WriteTimeout：长查询靠 Agent 侧与流墙钟兜底，避免过早误杀 |
| Agent LLM 调用（单次） | `LLM_TIMEOUT_S` | **90s** | OpenAI SDK `timeout`，单次 chat；含重试的 `chat_json` 可能 ×2 |
| Agent SQL 执行 | `SQL_MAX_EXECUTION_MS` + pymysql `read_timeout` | **10s**（read_timeout = 15s） | MySQL `MAX_EXECUTION_TIME` 提示 + 驱动兜底；`write_timeout` 5s |
| Agent 并发槽等待（JSON 路径） | `QUEUE_TIMEOUT_S` | **120s** | 等 `BoundedSemaphore(4)`；超时 → 503 `service_busy`（并计 `agent_slot_rejected_total{path="json"}`） |
| Agent 并发槽（SSE 路径） | `_runs.acquire(blocking=False)` | **0** | 满了立即 503，不占连接排队 |
| Agent SSE 心跳 | `HEARTBEAT_S` | **15s** | 静默超过 15s 发 `: ping` 注释行，防代理判空闲断连 |
| Agent 断线检测 | `request.is_disconnected()` | 每轮循环 | 断线 → `stop_stream`：图继续跑完但不发事件，槽位到 run 真正结束才归还 |

### 超时层级关系（谁先退出）

```
正常 SSE 请求：
  frontend 120s  <  gateway streamWallClock 5min
  单次 LLM 90s  <  单条查询实际 8~40s

上游卡住：
  连响应头都不回 → Gateway ResponseHeaderTimeout 15s → 502 agent_unreachable
  发了 meta 后卡住 → Gateway streamWallClock 5min → error(stream_wall_clock) + 审计 http_error

客户端断开：
  frontend 主动 abort / 网络断 → Gateway r.Context 取消 → 审计 client_disconnected
  → Agent 工作线程继续跑完（checkpoint 落到一致终态）→ 对账 GET /query/{tid} 可得 completed

过载：
  Gateway 令牌桶 → 429 + Retry-After（不进入 Agent）
  Agent 槽位（JSON）→ 排队 ≤120s → 超时 503
  Agent 槽位（SSE）→ 立即 503
```

### 一个值得注意的边界

`.env.gateway` 里 `AGENT_TIMEOUT_SEC=120`，恰好等于前端 fetch 超时 120s：两者会同时到点，客户端先 abort 的话就看不到网关的 502。
**建议**：把 `AGENT_TIMEOUT_SEC` 设成比前端更小（如 90），保证错误来自网关、前端能拿到明确错误码；前端只作最后的兜底。

---

## 二、断线 / 取消语义（项目里的取舍）

| 场景 | 客户端 | Gateway | Agent |
|---|---|---|---|
| 用户点「停止等待」 | abort → `client_cancelled`，**不**触发对账（用户明确不想等了） | 感知 ctx cancel → 记 `client_disconnected` | `stop_stream`：不再发事件，图继续跑完 |
| 网络断线 / 超时 | 收到过 `meta`（有 thread_id）→ 自动调用 `GET /query/{tid}` 对账 | 同上 | 同上 |
| 上游卡住（mid-stream） | 收到 `error` 帧 `stream_wall_clock` 或流关闭 | 墙钟到点 → 写 error 帧 → 记 `http_error` | 上游 Agent 的 ctx 被取消（本次修复：墙钟 ctx 现在真的传给上游请求） |
| 上游连头都不回 | Gateway 直接 502 JSON（不会先发 200 空流） | ResponseHeaderTimeout 15s | 请求被取消 |

**为什么断线后不真正取消图？**

- 图已经跑到一半（checkpoint 已写），中途 `break` 会留下半成品 checkpoint —— 历史上正是这个 bug 让对账接口把半成品误判成 `completed`（见 `GATEWAY-SSE-DESIGN.md`）。
- 已花出去的 LLM 调用不该浪费；让图跑完，checkpoint 落到一致终态，客户端靠对账拿结果。
- **代价**：槽位被占到 run 真正结束（本次实测：mock delay 500ms×4 次调用 → 断线后约 2.2s 才完成，`agent_active_runs` 才归零）；单个节点的 LLM 调用无法被中断（只能等它自己超时 90s）。
- **如果要做真取消**：需要在每个节点边界检查取消信号 + 给 LLM 客户端传可取消的 context + 明确「取消后半成品 checkpoint 如何标注」的状态机，不能只在循环里 `break`。

---

## 三、测试与实测

### Go 单元测试（`gateway/internal/api/timeout_test.go`）

| 测试 | 做法 | 结果 |
|---|---|---|
| `TestSSEWallClockStalledUpstream` | 假上游发完 `meta` 后挂住；`streamWallClock` 调到 150ms | ✅ 150ms 内收到 `error` 帧（`stream_wall_clock`）；审计 `error_code=stream_wall_clock`，不是 `client_disconnected` |
| `TestStreamStalledBeforeHeadersBounded` | 假上游不回响应头；`StreamResponseHeaderTimeout` 调到 100ms | ✅ 100ms 内返回 502 `agent_unreachable`，不会挂 5 分钟 |

> **写测试时抓到的真 bug**：`streamQuery` 之前先 `QueryStream(r.Context(), ...)` 再建墙钟 ctx ——
> 上游请求绑的是 `r.Context()`，墙钟到点根本不会取消上游请求，`relayEvents` 仍阻塞在 body 读上，
> 5 分钟墙钟实际不生效。已修复：先建墙钟 ctx，再传给 `QueryStream/ResumeStream`。
> （测试第一次跑直接挂死，就是这个原因。）

### 集成探针（`project_a/loadtest/timeout_probe.py`）

环境：mock agent `LLM_MOCK_DELAY_MS=500`（4 次 LLM ≈ 2s/查询），Gateway 8084 高限流。

**A. 客户端收到 `meta` 后立即断线：**

| 观察项 | 实测值 |
|---|---|
| 首次快照（断线后 11ms） | `in_progress` |
| 最终快照（断线后 2.216s） | `completed` |
| `agent_active_runs` | 断线后仍为 1，run 结束后回 0（归零耗时 0.56s，主要是 trace flush 滞后） |
| Gateway 审计行 | `status: "client_disconnected"`，`latency_ms: 23`（网关 23ms 就知道客户端走了） |
| 结论 | 客户端走了，服务端不浪费已有调用：跑完 → 对账能拿完整结果；代价是槽位占用到跑完 |

**B. 慢客户端（每读一个事件睡 0.5s）：**

| 观察项 | 实测值 |
|---|---|
| 事件序列 | `meta` → `progress` ×9 → `final`（共 11 个事件） |
| 端到端耗时 | 5.56s（其中 5s 是客户端自己慢读） |
| `agent_active_runs` 结束值 | 0（槽位正常归还） |
| 结论 | 慢客户端不会让工作线程挂死或泄槽位 |

**C. 首次快照的小细节**：第一次探针时断线后 16ms 查快照得到 `404 thread_not_found`（thread 还没写完第一份 checkpoint）；
约 190ms 后变为 `in_progress`。含义：**刚创建的 thread 在第一个节点落盘前快照是 404**，客户端对账时要把 404 当作「还没落盘」重试，而不是「不存在」。

---

## 四、怎么跑

```powershell
# 1. Go 测试（gateway 目录，要求 Go 1.22+）
cd gateway
go test ./internal/api/ -run 'TestSSE|TestStream' -v
cd ..

# 2. 另开两个 PowerShell 窗口（仓库根目录）
#    窗口 A：慢一点的 mock agent
$env:LLM_MOCK = '1'; $env:LLM_MOCK_DELAY_MS = '500'
.venv312\Scripts\python.exe -m project_a.service --port 8012

#    窗口 B：高限流 gateway，审计日志重定向到文件
$env:GATEWAY_ADDR = '127.0.0.1:8084'; $env:AGENT_BASE_URL = 'http://127.0.0.1:8012'
$env:RATE_PER_SECOND = '10000'; $env:RATE_BURST = '10000'
.\gateway\bin\gateway.exe *> "$env:TEMP\gateway-8084.log"

# 3. 再开一个 PowerShell 跑探针
$KEY = 'dev-local-key-change-me'   # 换成 gateway\.env.gateway 里 GATEWAY_API_KEYS 的任意一个
.venv312\Scripts\python.exe -m project_a.loadtest.timeout_probe `
  --gateway http://127.0.0.1:8084 --agent http://127.0.0.1:8012 --api-key $KEY `
  --gateway-log "$env:TEMP\gateway-8084.log"
```

报告 JSON 落在 `project_a/loadtest/reports/timeout-probe-*.json`。
