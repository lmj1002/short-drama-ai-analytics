"""项目 A · AgentState

与 `01-state-and-node-design.md` §四 的契约**逐字段对齐**，唯一的增补是
`node_trace`：每个节点追加一条执行记录，用于回放和 eval 归因。

为什么 `node_trace` 不放在 `sql_attempt_history` 里：
后者只记 SQL 修复，而排查「这一步为什么走了这条路」需要全流程轨迹。
它用 `add` reducer 追加，节点只返回本轮新增项。
"""

from __future__ import annotations

from operator import add
from typing import Annotated, Any

from typing_extensions import TypedDict


class AgentState(TypedDict, total=False):
    # 1. 用户输入
    original_query: str
    normalized_query: str

    # 2. ParseIntentNode
    intent_type: str
    metric_keys: list[str]
    dimensions: dict[str, Any]
    time_ranges: dict[str, Any]
    query_constraints: dict[str, Any]
    unresolved_items: list[dict[str, Any]]

    # 3. ValidateRequestNode
    request_valid: bool
    validation_errors: list[dict[str, Any]]

    # 4. ClarifyNode
    clarification_question: str
    clarification_options: list[str]
    clarification_answer: str
    awaiting_clarification: bool
    clarification_round: int
    clarification_history: Annotated[list[dict[str, Any]], add]

    # 5. GenerateSQLNode
    generated_queries: list[dict[str, Any]]
    selected_tables: list[str]
    calculation_plan: list[dict[str, Any]]
    sql_generation_error: dict[str, Any] | None

    # 6. ValidateSQLNode
    sql_valid: bool
    validated_queries: list[dict[str, Any]]
    sql_validation_errors: list[dict[str, Any]]

    # 7. RepairSQLNode
    sql_retry_count: int
    sql_attempt_history: Annotated[list[dict[str, Any]], add]

    # 8. ExecuteSQLNode
    execution_succeeded: bool
    query_results: dict[str, Any]
    sql_execution_errors: list[dict[str, Any]]
    execution_metrics: dict[str, Any]

    # 9. CalcNode
    calculation_succeeded: bool
    metric_results: list[dict[str, Any]]
    calculation_errors: list[dict[str, Any]]
    data_quality_warnings: list[dict[str, Any]]

    # 10. AnalysisOutputNode
    insights: list[dict[str, Any]]
    final_answer: str
    suggested_followups: list[str]

    # 11. 终止错误
    fatal_error: dict[str, Any] | None

    # 12. 可观测性（本实现新增，见模块 docstring）
    node_trace: Annotated[list[dict[str, Any]], add]


def initial_state(user_query: str, extra: dict[str, Any] | None = None) -> AgentState:
    state: AgentState = {
        "original_query": user_query,
        "clarification_round": 0,
        "clarification_history": [],
        "sql_retry_count": 0,
        "sql_attempt_history": [],
        "data_quality_warnings": [],
        "node_trace": [],
    }
    if extra:
        state.update(extra)
    return state
