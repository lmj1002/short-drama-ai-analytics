"""ErrorOutputNode —— 不可恢复错误的统一出口

契约（§7.10）：不泄漏数据库结构、SQL 或异常堆栈。

对用户的措辞与对日志的细节分开：`fatal_error` 内部保留完整信息（进 trace 便于排障），
`final_answer` 只给面向用户的说明。
"""

from __future__ import annotations

from typing import Any

from ..deps import trace
from ..state import AgentState

_USER_MESSAGES = {
    "clarification_exhausted": "这个问题我还需要更多信息才能查准，建议拆成更具体的问题再问一次。",
    "sql_retry_exhausted": "没能生成可执行的查询，可能是问题涉及的指标或维度暂时不支持。",
    "no_sql_generated": "没能理解这个问题想查什么，换个说法试试？",
    "no_metric_computed": "查询执行了，但没有算出可用的结果，可能是时间范围内没有数据。",
    "out_of_scope_request": "这个系统只做只读的数据查询，不能删除或修改数据。想看数据的话，告诉我要看哪个指标和时间范围。",
    "time_out_of_range": "查询的时间范围超出了现有数据的覆盖区间，换一个更近的时间试试。",
    "default": "处理这个问题时出错了，请稍后重试或换个问法。",
}


def error_output_node():
    def node(state: AgentState) -> dict[str, Any]:
        existing = state.get("fatal_error") or {}
        code = existing.get("code") or "default"

        if not existing:
            # 错误码优先取 **validation_errors** —— 它比下游的通用错误更精确
            # （例如 time_out_of_range / out_of_scope_request 都是校验阶段产生的）
            validation_codes = [e.get("code") for e in (state.get("validation_errors") or [])]
            if "out_of_scope_request" in validation_codes:
                code = "out_of_scope_request"
            elif "time_out_of_range" in validation_codes:
                code = "time_out_of_range"
            elif "clarification_exhausted" in validation_codes:
                code = "clarification_exhausted"
            elif (state.get("time_ranges") or {}).get("current") is None:
                code = "missing_time"
            elif state.get("sql_generation_error"):
                code = "no_sql_generated"
            elif state.get("calculation_errors"):
                code = "no_metric_computed"
            elif state.get("sql_retry_count", 0) >= 1:
                code = "sql_retry_exhausted"

        audit = {
            "code": code,
            "validation_errors": (state.get("validation_errors") or [])[:5],
            "sql_generation_error": state.get("sql_generation_error"),
            "sql_validation_errors": (state.get("sql_validation_errors") or [])[:5],
            "sql_execution_errors": (state.get("sql_execution_errors") or [])[:5],
            "calculation_errors": (state.get("calculation_errors") or [])[:5],
            "sql_retry_count": state.get("sql_retry_count", 0),
        }

        return {
            "fatal_error": audit,
            "final_answer": _USER_MESSAGES.get(code, _USER_MESSAGES["default"]),
            "insights": [],
            "suggested_followups": [
                "换个时间范围再问一次",
                "把「前十」改成具体的剧名",
            ],
            "node_trace": [trace("ErrorOutputNode", code=code)],
        }

    return node
