"""项目 A · LangGraph 主图

结构与 `01-state-and-node-design.md` §一 完全一致：

    START → ParseIntent → ValidateRequest
              ├─ 需澄清 → Clarify ─(interrupt)─→ ParseIntent
              └─ 通过   → GenerateSQL → ValidateSQL
                            ├─ 不合法且未超限 → RepairSQL → ValidateSQL
                            └─ 合法 → ExecuteSQL
                                  ├─ 可修复错误 → RepairSQL
                                  ├─ 不可修复   → ErrorOutput → END
                                  └─ 成功 → Calc → AnalysisOutput → END

两个循环各自的计数器：
- `clarification_round` 在 ValidateRequest 里与上限比较
- `sql_retry_count`     在 ValidateSQL / ExecuteSQL 的路由里与上限比较
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from .config import RuntimeConfig
from .deps import Deps, traced
from .nodes import (
    analysis_output_node,
    calc_node,
    clarify_node,
    error_output_node,
    execute_sql_node,
    generate_sql_node,
    parse_intent_node,
    repair_sql_node,
    validate_request_node,
    validate_sql_node,
)
from .state import AgentState


# ----------------------------- 路由函数 -----------------------------
# 这些错误**问也问不出来**（用户没法通过回答补救），必须直接走错误出口。
# 漏掉它们的后果是：ClarifyNode 拿到空的 unresolved 而崩溃，
# 或者把「你帮我删下表」变成「你想看哪个指标？」这种荒谬追问。
NON_CLARIFIABLE = {
    "out_of_scope_request",
    "missing_time",
    "clarification_exhausted",
}


def route_after_validate_request(state: AgentState, deps: Deps) -> str:
    if state.get("request_valid"):
        return "generate"
    codes = {e.get("code") for e in (state.get("validation_errors") or [])}
    if codes & NON_CLARIFIABLE:
        return "error"
    if not state.get("unresolved_items"):
        return "error"
    if state.get("clarification_round", 0) >= deps.cfg.flow.max_clarification_rounds:
        return "error"
    return "clarify"


def route_after_validate_sql(state: AgentState, deps: Deps) -> str:
    if state.get("sql_valid"):
        return "execute"
    if state.get("sql_retry_count", 0) >= deps.cfg.flow.max_sql_retries:
        return "error"
    return "repair"


def route_after_execute(state: AgentState, deps: Deps) -> str:
    if state.get("execution_succeeded"):
        return "calc"
    errors = state.get("sql_execution_errors") or []
    repairable = bool(errors) and all(
        e.get("code") in {"sql_repairable_error", "sql_syntax_error", "sql_semantic_error"} for e in errors
    )
    if repairable and state.get("sql_retry_count", 0) < deps.cfg.flow.max_sql_retries:
        return "repair"
    return "error"


# ----------------------------- 组装图 -----------------------------
def build_graph(deps: Deps | None = None, checkpointer: Any = None):
    deps = deps or Deps.real()
    tr = getattr(deps, "tracer", None)
    traced_enabled = tr is not None and getattr(tr, "enabled", False)

    def wrap(name: str, fn):
        """开了追踪才包装饰器，否则保持原样——少一层函数调用，eval 也更快。"""
        return traced(deps, name)(fn) if traced_enabled else fn

    g: StateGraph = StateGraph(AgentState)

    g.add_node("parse_intent", wrap("ParseIntentNode", parse_intent_node(deps)))
    g.add_node("validate_request", wrap("ValidateRequestNode", validate_request_node(deps)))
    g.add_node("clarify", wrap("ClarifyNode", clarify_node()))
    g.add_node("generate_sql", wrap("GenerateSQLNode", generate_sql_node(deps)))
    g.add_node("validate_sql", wrap("ValidateSQLNode", validate_sql_node()))
    g.add_node("repair_sql", wrap("RepairSQLNode", repair_sql_node(deps)))
    g.add_node("execute_sql", wrap("ExecuteSQLNode", execute_sql_node(deps)))
    g.add_node("calc", wrap("CalcNode", calc_node()))
    g.add_node("analysis_output", wrap("AnalysisOutputNode", analysis_output_node(deps)))
    g.add_node("error_output", wrap("ErrorOutputNode", error_output_node()))

    g.add_edge(START, "parse_intent")
    g.add_edge("parse_intent", "validate_request")
    g.add_conditional_edges(
        "validate_request",
        lambda s: route_after_validate_request(s, deps),
        {"clarify": "clarify", "generate": "generate_sql", "error": "error_output"},
    )
    g.add_edge("clarify", "parse_intent")
    g.add_edge("generate_sql", "validate_sql")
    g.add_conditional_edges(
        "validate_sql",
        lambda s: route_after_validate_sql(s, deps),
        {"execute": "execute_sql", "repair": "repair_sql", "error": "error_output"},
    )
    g.add_edge("repair_sql", "validate_sql")
    g.add_conditional_edges(
        "execute_sql",
        lambda s: route_after_execute(s, deps),
        {"calc": "calc", "repair": "repair_sql", "error": "error_output"},
    )
    g.add_edge("calc", "analysis_output")
    g.add_edge("analysis_output", END)
    g.add_edge("error_output", END)

    return g.compile(checkpointer=checkpointer)


# ----------------------------- checkpointer 选型 -----------------------------
def make_checkpointer(cfg: RuntimeConfig | None = None):
    """`01-state-and-node-design.md` §九 决策 5 的落地。

    - sqlite（默认）：本地文件，重启不丢，适合开发和 demo；
    - memory：进程内，跑 eval 时最快；
    - redis：需要 Redis 带 RediSearch 模块（redis 5.0 没有，需 Redis Stack）。
      当前环境是 redis:5.0.14，因此**不启用**，保留分支便于切生产。
    """
    cfg = cfg or RuntimeConfig.load()
    kind = (cfg.flow.checkpointer or "sqlite").lower()

    if kind == "memory":
        return InMemorySaver()

    if kind == "redis":
        try:
            from langgraph.checkpoint.redis import RedisSaver  # type: ignore

            return RedisSaver.from_conn_string(cfg.flow.redis_url)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(
                f"Redis checkpointer 不可用（{e}）。当前 redis:5.0 缺少 RediSearch 模块，"
                f"请改用 CHECKPOINTER=sqlite 或部署 Redis Stack。"
            ) from e

    # sqlite
    from langgraph.checkpoint.sqlite import SqliteSaver

    path = Path(cfg.flow.sqlite_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    return SqliteSaver(conn)


def graph_mermaid() -> str:
    """导出图结构，供文档与 README 使用（不依赖外部服务）。"""
    deps = Deps.real()
    compiled = build_graph(deps, checkpointer=None)
    try:
        return compiled.get_graph().draw_mermaid()
    except Exception as e:  # noqa: BLE001
        return f"<!-- mermaid 导出失败: {e} -->"
