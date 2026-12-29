"""项目 A · HTTP 服务

把 `project_a/agent/` 里的图包成可以跨请求续跑的 HTTP 会话：

- 一次提问 = `POST /api/v1/query`，图在 ClarifyNode 中断时返回 `need_clarification`；
- 用户回答 = `POST /api/v1/query/{thread_id}/resume`，用同一 thread_id 恢复。

设计约束：
- **不改 `agent/` 任何代码**（口径、节点、prompt 一律不动，19 条 eval 不受影响）；
- 状态由 LangGraph checkpointer 持久化，进程重启后已中断的 thread 仍可恢复；
- 每个请求独立构造 `Deps`（tracer 内含 `_root` / `_span_stack` 可变状态，
  共享会串 trace），checkpointer 全局共享（其内部有锁）。
"""
