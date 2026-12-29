# 项目 A · Agent 服务（FastAPI）与可观测性

> 内容：`/metrics`（Prometheus 文本指标）+ trace 上下文跨进程贯通。
> 压测见 `project_a/loadtest/README.md`。

## 启动

```powershell
cd short-drama-ai-analytics          # 仓库根目录
.venv312\Scripts\python.exe -m project_a.service --port 8001
# 负载测试 / 无真实模型的场景：
$env:LLM_MOCK = '1'; $env:LLM_MOCK_DELAY_MS = '50'
.venv312\Scripts\python.exe -m project_a.service --port 8011
```

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/query` | 提问；`Accept: text/event-stream` 走 SSE，否则整包 JSON |
| POST | `/api/v1/query/{thread_id}/resume` | 回答澄清，续跑同一 thread |
| GET | `/api/v1/query/{thread_id}` | 对账：读 thread 最后快照（不推进图） |
| GET | `/api/v1/health` | 组件健康：mysql / checkpointer / model |
| GET | `/metrics` | Prometheus 文本指标（不鉴权） |

## 指标（Prometheus 文本格式）

### Gateway（`http://127.0.0.1:8080/metrics`，不鉴权、不写审计）

| 指标 | 类型 | 标签 | 说明 |
|---|---|---|---|
| `gateway_requests_total` | counter | `route`(query/resume/snapshot/health/other), `http_status` | 请求数 |
| `gateway_request_duration_seconds` | histogram | `route` | 端到端耗时（桶 5ms~300s） |
| `gateway_in_flight_requests` | gauge | `route` | 在途请求数 |
| `gateway_rate_limited_total` | counter | — | 令牌桶拒绝（429） |
| `gateway_auth_failed_total` | counter | — | API Key 鉴权失败（401） |
| `gateway_upstream_error_total` | counter | — | 上游 502/503/504 |
| `gateway_client_disconnected_total` | counter | — | SSE 客户端中途断开 |
| `gateway_tokens_total` | counter | `kind="total"` | 从审计条目里取到的 token 合计 |
| `gateway_llm_calls_total` | counter | — | LLM 调用次数合计 |

### Agent 服务（`http://127.0.0.1:8001/metrics`）

| 指标 | 类型 | 标签 | 说明 |
|---|---|---|---|
| `agent_active_runs` | gauge | — | 当前占用执行槽位的 run 数（上界 = `MAX_CONCURRENT_RUNS=4`） |
| `agent_runs_total` | counter | `status`(completed/need_clarification/failed/error) | 按终态计数的 run |
| `agent_run_duration_seconds` | histogram | — | 从拿到槽位到 run 结束 |
| `agent_queue_wait_seconds` | histogram | — | JSON 路径等 `BoundedSemaphore` 的时间 |
| `agent_slot_rejected_total` | counter | `path`(json/sse) | 拿不到槽位被拒（json 等 120s 超时 / sse 立即 503） |
| `agent_llm_calls_total` | counter | — | 整次 run 累计 LLM 调用 |
| `agent_llm_tokens_total` | counter | `kind="total"` | 整次 run 累计 token |
| `agent_http_requests_total` | counter | `route`, `http_status` | FastAPI 层请求计数 |
| `agent_http_request_duration_seconds` | histogram | `route` | FastAPI 层耗时（流式请求只计到响应头返回） |

> 实现见 `gateway/internal/metrics/metrics.go` 与 `project_a/service/metrics.py`：零第三方依赖，
> 手写 Prometheus text exposition v0.0.4。以后换 `prometheus/client_golang` 只需替换这一层。

## trace 上下文贯通

```
Client ──▶ Gateway ──────────────────────────▶ Agent(FastAPI) ──▶ LangGraph 节点 ──▶ LLM
             │  生成 trace_id（审计行）            │ 读 traceparent / X-Request-Id
             │  traceparent = f(trace_id)          │ 写进 Langfuse trace.metadata
             │  透传给上游：                        │   - gateway_trace_id = 审计行 trace_id
             │   X-Request-Id: <trace_id>          │   - traceparent = W3C 值
             │   traceparent: 00-<32hex>-<16hex>-01│
             ▼                                     ▼
     审计行 trace_id ──────────────────────▶ Langfuse trace metadata.gateway_trace_id
```

- **Gateway 侧**（`gateway/internal/audit/audit.go`、`agentclient/client.go`）：
  - 审计中间件生成 `trace_id`，同时派生 W3C `traceparent`（`00-<sha256(trace_id)[:16]hex>-<16hex>-01`；入站已带则沿用）；
  - 所有发往 Agent 的请求（JSON / SSE / health / snapshot）都带 `traceparent` 与 `X-Request-Id`。
- **Agent 侧**（`project_a/service/app.py`、`runtime.py`）：
  - FastAPI 从请求头取 `traceparent` 与 `X-Request-Id`，作为 `trace` 字典传进 runtime；
  - `LangfuseTracer.start_trace(..., metadata=...)` 把它写进 trace metadata。

### 验证记录（2026-12-23）

一条经 Gateway 的查询：

| 位置 | 值 |
|---|---|
| Gateway 审计行 `trace_id` | `18f3e26ae9a9ec30-2` |
| 响应 `request_id` | `18f3e26ae9a9ec30-2`（一致） |
| 上游收到的 `traceparent` | `00-60007a041ba90a4bb4d77a8758aec403-dea26340efddf4d4-01` |
| Langfuse trace metadata | `gateway_trace_id: 18f3e26ae9a9ec30-2`、`traceparent: 00-60007a04...-01`、`model`、`anchor_date` |
| Gateway `/metrics` | `gateway_requests_total{route="query",http_status="200"} 1`、`gateway_tokens_total{kind="total"} 8331`、`gateway_llm_calls_total 4` |
| Agent `/metrics` | `agent_runs_total{status="completed"} 1`、`agent_llm_tokens_total{kind="total"} 8331`、`agent_active_runs 0` |

**审计行 → trace 的查法**：从 Gateway 日志取 `trace_id` → 在 Langfuse trace 里按 `metadata.gateway_trace_id` 搜索（或直接点响应里的 `trace_url`）；两者是同一个字符串。

## 测试

```powershell
cd gateway
go test ./...      # 含 TestMetricsAndTraceparent；要求 Go 1.22+
```

`TestMetricsAndTraceparent` 覆盖：`/metrics` 输出、401 计数、`traceparent` W3C 格式、`X-Request-Id` 与审计行 `trace_id` 一致。
