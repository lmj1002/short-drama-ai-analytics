# 项目 A · 负载测试

> 同目录相关文档：`TIMEOUT-SEMANTICS.md`（超时预算 / 断线语义）、`FAULT-INJECTION.md`（故障注入 / 幂等恢复）；
> 观测指标见 `project_a/service/README.md`。

## 怎么跑

### 1. 用 mock 模型起 Agent 服务（不花钱、可复现）

```powershell
cd short-drama-ai-analytics          # 仓库根目录

$env:LLM_MOCK = '1'; $env:LLM_MOCK_DELAY_MS = '50'
.venv312\Scripts\python.exe -m project_a.service --port 8011
```

- `LLM_MOCK=1`：用 `project_a/eval/.llm_cache.jsonl` 的录制缓存回放（必须用录过的问句，默认 `这周投放 ROI 怎么样？`）。
- `LLM_MOCK_DELAY_MS=50`：每次 LLM 调用固定睡 50ms，模拟模型耗时。一次查询约 4 次 LLM 调用 → 约 200ms 模型时间。
- 可选：`LLM_MOCK_FAIL_RATE=0.2` 注入失败（后面 ⑥ 会用到）。

### 2. 起两个 Gateway

```powershell
# 构建（仓库根目录；要求 Go 1.22+）
cd gateway
go build -o bin\gateway.exe .\cmd\server
cd ..

# A. 容量测试用：把限流调高，避免 429 掩盖容量结论（另开一个 PowerShell）
$env:GATEWAY_ADDR = '127.0.0.1:8082'; $env:AGENT_BASE_URL = 'http://127.0.0.1:8011'
$env:RATE_PER_SECOND = '10000'; $env:RATE_BURST = '10000'
.\gateway\bin\gateway.exe

# B. 限流验证用：沿用 .env.gateway 的默认限流（0.5/s，burst 3；再开一个 PowerShell）
$env:GATEWAY_ADDR = '127.0.0.1:8083'; $env:AGENT_BASE_URL = 'http://127.0.0.1:8011'
.\gateway\bin\gateway.exe
```

### 3. 跑压测

```powershell
$KEY = 'dev-local-key-change-me'   # 换成 gateway\.env.gateway 里 GATEWAY_API_KEYS 的任意一个

# JSON 路径（会排队等并发槽位，最多 QUEUE_TIMEOUT_S=120s）
.venv312\Scripts\python.exe -m project_a.loadtest.run_loadtest `
  --base-url http://127.0.0.1:8082 --api-key $KEY --mode json `
  --levels 1,2,4,8,16,32 --requests-per-worker 4 `
  --limit-url http://127.0.0.1:8083 --limit-count 10 --tag json

# SSE 路径（拿不到并发槽位立即 503，不排队）
.venv312\Scripts\python.exe -m project_a.loadtest.run_loadtest `
  --base-url http://127.0.0.1:8082 --api-key $KEY --mode sse `
  --levels 1,2,4,8,16 --requests-per-worker 4 --tag sse
```

报告写在 `project_a/loadtest/reports/loadtest-<时间>-<tag>.md` 与同名 `.json`（含逐请求样本）。

## 实测结果（2026-12-23，mock delay 50ms/次 LLM，单条查询约 4 次 LLM）

### JSON 路径（`loadtest-20261223-170915-json.md`）

| 并发 C | 请求数 | 成功 | 429 | 503 | 吞吐(req/s) | p50(ms) | p95(ms) | p99(ms) | 估算槽位占用 |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 4 | 4 | 0 | 0 | 2.31 | 399 | 469 | 469 | 0.96 |
| 2 | 8 | 8 | 0 | 0 | 4.78 | 414 | 426 | 426 | 1.98 |
| 4 | 16 | 16 | 0 | 0 | 8.99 | 437 | 489 | 489 | 3.73 |
| 8 | 32 | 32 | 0 | 0 | 9.04 | 860 | 968 | 1371 | 3.75 |
| 16 | 64 | 64 | 0 | 0 | 9.79 | 1556 | 1765 | 1796 | 4.06 |
| 32 | 128 | 128 | 0 | 0 | 9.07 | 3464 | 3704 | 3734 | 3.76 |

### SSE 路径（`loadtest-20261223-171419-sse.md`）

| 并发 C | 请求数 | 成功 | 503 | 吞吐(req/s) | p50(ms) | p95(ms) | 说明 |
|---:|---:|---:|---:|---:|---:|---:|---|
| 1 | 4 | 4 | 0 | 2.15 | 424 | 460 | 正常 |
| 2 | 8 | 8 | 0 | 4.63 | 427 | 450 | 正常 |
| 4 | 16 | 16 | 0 | 9.46 | 405 | 475 | 刚好打满 4 槽 |
| 8 | 32 | 16 | 16 | 18.87 | 50 | 452 | 一半立即 503 |
| 16 | 64 | 16 | 48 | 36.11 | 14 | 462 | 3/4 立即 503 |

### 限流验证（默认配置 0.5/s、burst 3 的 :8083）

- 并发发 10 个：`200` 3 个、`429` 7 个；429 带 `Retry-After: 3`。
- 说明：超出的请求在 Gateway 就被拒，不进入 Agent、不占并发槽位。

## 结论

1. **执行槽位确实是瓶颈**：`MAX_CONCURRENT_RUNS=4` 下，吞吐平台约 **9~10 req/s**（mock 单请求服务时间 ≈ 0.4s），
   `吞吐 × 单请求服务时间 ≈ 4`，与 `BoundedSemaphore(4)` 吻合。
2. **两条路径的过载语义不同**：
   - JSON 路径：超额请求排队等槽位 → p50 随并发线性增长（C=32 时 3.5s），吞吐不变；
   - SSE 路径：`acquire(blocking=False)`，满了**立即 503**，不占连接排队。
   这是有意的取舍（流式连接上排队体验与资源占用都不划算），代价是客户端要自己重试。
3. **限流是独立的一层**：令牌桶（Gateway，每 key）与并发槽（Agent，进程内全局）是两道独立的阀门；
   C=32 的高并发在 :8082 没被 429 拦，是因为把限流调高了；默认配置下 10 并发里 7 个在网关就被拒。
4. **单进程槽位在多副本下失效**：`BoundedSemaphore` 是进程内的；横向扩容到 N 个副本后全局并发上限变成 N×4，
   且同一 thread 的互斥锁也只在本进程有效 —— 这正是 `10` 号文档 §7「不能靠粘性会话解决正确性」的由来。

## 口径与限制（诚实说明）

- 模型是 **mock**（eval 录制缓存 + 固定延迟），延迟数字只反映服务链路与槽位调度，**不代表真实 LLM 耗时**。
- 数据库是真实 MySQL mock 库；每个请求都新建 thread 并写 sqlite checkpointer。
- Gateway 与 Agent 都在同一台机器上（回环网络），没有跨机网络延迟。
- 压测时的限流被调高（10000/s），只用于看容量上限；限流行为单独在默认配置网关上验证。
- 只测了 1 个 Gateway 副本 + 1 个 Agent 副本（uvicorn 单进程）。
