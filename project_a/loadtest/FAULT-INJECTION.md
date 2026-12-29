# 项目 A · 故障注入 / 幂等 / 恢复对照

> 脚本：`project_a/loadtest/fault_probe.py`（自己起停一个专用 Agent 进程，SIGKILL 模拟硬崩）。
> 实测报告：`project_a/loadtest/reports/fault-probe-20261224-110141.json`。

---

## 一、实测结果（2026-12-24）

环境：独立 Agent 进程（端口 8013）、`LLM_MOCK=1` + `LLM_MOCK_DELAY_MS=800`（4 次 LLM ≈ 3.2s/查询）、
独立 sqlite checkpointer（系统临时目录下的 `fault-probe-8013.sqlite`，Windows 为 `$env:TEMP`）、关闭 Langfuse（避免 flush 延迟干扰）。

### S1：run 中途 `kill -9`

| 步骤 | 观察 |
|---|---|
| SSE 开流拿到 `thread_id`，等 1.2s 后 `kill -9` | 进程确认 down |
| 重启 Agent → `GET /api/v1/query/{tid}` | `200`，`status: in_progress` |
| 尝试 `POST /query/{tid}/resume` | `409 not_awaiting_clarification` |
| 再次快照 | 仍是 `in_progress` |

**结论**：图跑到一半被硬杀后，checkpoint 留在「有 next、无 interrupt」的半成品态；
`snapshot` 正确地报 `in_progress`（不会再误判 completed），但**没有自动恢复入口**：
resume 只接受「等澄清」的 thread，所以这个 thread 会永远停在 `in_progress`。
恢复动作是**重新提问（新 thread）**；要真正「从断点续跑」需要 run 认领 / 租约 / 重试机制（`10` 号文档 C06，未做）。

### S2：等澄清时 `kill -9` → 重启 → resume

| 步骤 | 观察 |
|---|---|
| `POST /query`（「这周表现最好的十部剧是哪些？」） | `200 need_clarification`（round 1） |
| `kill -9` → 重启 → `GET /query/{tid}` | `200 need_clarification`（interrupt 完整保留） |
| `POST /resume {"answer":"ctr"}` | `200 completed`，拿到完整 `final_answer` |
| 再次 `POST /resume`（重复提交） | `409 not_awaiting_clarification` |

**结论**：澄清挂起态完全落在 sqlite checkpointer 里，进程重启后原 `thread_id` 可直接续跑 —— 这正是「会话续跑」设计要保住的核心语义。

### S3：幂等保护（重复 / 不存在的 thread）

| 场景 | 结果 |
|---|---|
| 对已 `completed` 的 thread 再 `resume` | `409 not_awaiting_clarification` |
| 对不存在的 thread `resume` | `404 thread_not_found` |

**结论**：`_require_awaiting()` 显式拦住了「对已结束 thread 调 `Command(resume)` 会静默返回旧结果」的 LangGraph 行为（之前会话里实测过的坑）。

---

## 二、《崩溃点 → 状态 → 恢复动作》表

| 崩溃点 | 落盘状态（sqlite checkpoint） | 重启后 `GET /query/{tid}` | 能否 resume | 恢复动作 |
|---|---|---|---|---|
| 刚提交、第一个节点还没落盘 | 无记录 | `404 thread_not_found` | 否（404） | 重新提问（新 thread） |
| run 中途（有节点已完成，`next` 非空） | 有 checkpoint，无 interrupt，`next` 非空 | `200 in_progress` | 否（409） | 重新提问；从断点续跑需 run 认领/重跑机制（未做） |
| **等澄清（interrupt 挂起）** | 有 checkpoint，interrupt 存在 | `200 need_clarification` | **能** | 用原 `thread_id` 调 `/resume`（本次实测成功） |
| 已完成 / 失败终态 | 终态 | `200 completed / failed` | 否（409，幂等保护） | 无（不会静默返旧值） |
| 不存在的 thread | — | `404` | 否 | — |

补充：Gateway 本身无状态，杀掉重启不影响任何 thread；`thread_id` 就是恢复入口（客户端从 SSE `meta` 帧或响应体拿到）。

---

## 三、幂等与「图里有 DB 写副作用」怎么办

当前项目的图**只有只读 SQL**（`ValidateSQL` + 只读事务），所以崩溃后重跑 / 重复提交不会产生副作用 ——
这也是为什么现在可以「断线后让图跑完」「崩溃后直接重提」而不担心数据被写两遍。

如果将来图里有写副作用（发通知、写库、扣费），要按 **at-least-once** 设计，而不是幻想 exactly-once：

1. **幂等键**：给每个有副作用的动作用业务唯一键，例如 `(thread_id, node_name, attempt_no)` 或业务单号；
2. **去重表**：`UNIQUE(idem_key)`，写副作用前先 `INSERT ... ON DUPLICATE KEY` / 事务内判重，重复执行直接返回首次结果；
3. **checkpoint 与副作用不在同一事务**：崩溃可能落在「副作用已做、checkpoint 未写」或反之 —— 用 outbox / 幂等键兜底，而不是靠「同一个事务」；
4. **重放安全**：LangGraph `interrupt()` 恢复时会让所在节点**从头重跑**（上一轮实测过：tool 函数被调用 2 次），所以节点内的副作用必须自带幂等；
5. **客户端侧幂等**：`resume` 重复提交已有 `_require_awaiting` 拦成 409；HTTP 层若要更强，可加 `Idempotency-Key` 头 + 结果缓存。

---

## 四、怎么跑

```powershell
cd short-drama-ai-analytics          # 仓库根目录
.venv312\Scripts\python.exe -m project_a.loadtest.fault_probe
# 可选：--port 8013 --delay-ms 800
```

脚本会：清空系统临时目录（Windows 为 `$env:TEMP`）下的 `fault-probe-<port>.sqlite` → 起 Agent → 依次跑 S1/S2/S3 → 停进程 →
把结果写到 `project_a/loadtest/reports/fault-probe-<时间>.json`。
Agent 日志在 `$env:TEMP\fault-probe-agent-<port>.log`。

---

## 五、已知边界 / 未做

- **半成品 thread 的清理**：mid-run crash 后的 `in_progress` thread 不会被自动标记失败或清理；真实系统需要 TTL / 对账任务或 run 认领（C06）。
- **sqlite 单机限制**：多副本共享 checkpoint 要换 Postgres checkpointer，且需要 lease 防止两个 worker 推进同一个 thread（`10` 号文档 §7）。
- **并发 double-resume 竞态**：SSE 路径的 `resume_stream` 只在开流前做一次同步状态校验，`work()` 里的 `precheck` 在另一个线程执行 —— 本次未做并发 double-resume 实测，属于潜在风险点（JSON 路径有 `_thread_lock` 包住整个 `_run`，更安全）。
- **Gateway 崩溃**：无状态，未单独测；按设计重启后不影响 thread 状态。
