"""ExecuteSQLNode —— 执行已验证 SQL

契约（§7.7）：只执行，不修 SQL、不算指标、不动重试计数。

数据质量警告在这里产生（执行时能看到真实数据）：
- 结果为空：可能是日期写错，也可能是业务真的没有数据，要区分「窗口外」和「窗口内为 0」
- 结果被截断
- 关键列出现 NULL

这些警告最终由 AnalysisOutputNode 告知用户，不让模型自己"圆"一个数字。
"""

from __future__ import annotations

from typing import Any

from ..deps import Deps, trace
from ..state import AgentState


def _empty_reason(deps: Deps, sql: str, name: str) -> str | None:
    """结果为空时，判断是不是「查的日期不在数据窗口内」。"""
    try:
        row = deps.db.fetch_one(
            "SELECT MIN(DATE(event_dt)) AS lo, MAX(DATE(event_dt)) AS hi FROM watch_record"
        )
    except Exception:
        return None
    if not row or not row.get("lo"):
        return None
    return (
        f"结果为空。当前数据窗口是 {row['lo']} ~ {row['hi']}，"
        f"请确认问题的时间范围是否落在这个区间内。"
    )


def execute_sql_node(deps: Deps):
    def node(state: AgentState) -> dict[str, Any]:
        results: dict[str, Any] = {}
        errors: list[dict[str, Any]] = []
        metrics: dict[str, Any] = {}
        warnings: list[dict[str, Any]] = []

        for q in state.get("validated_queries") or []:
            name = q.get("name", "q")
            exec_result = deps.db.run_select(q["sql"])
            metrics[name] = {
                "elapsed_ms": exec_result.elapsed_ms,
                "row_count": exec_result.row_count,
                "truncated": exec_result.truncated,
                "ok": exec_result.ok,
            }

            if not exec_result.ok:
                err = dict(exec_result.error or {})
                err.setdefault("query_name", name)
                errors.append(err)
                continue

            results[name] = exec_result.rows

            if exec_result.row_count == 0:
                warnings.append(
                    {
                        "code": "empty_result",
                        "query_name": name,
                        "message": _empty_reason(deps, q["sql"], name) or "查询结果为空",
                    }
                )
            if exec_result.truncated:
                warnings.append(
                    {
                        "code": "truncated_result",
                        "query_name": name,
                        "message": f"结果超过 {deps.cfg.db.max_rows} 行，已被截断",
                    }
                )
            for row in exec_result.rows[:50]:
                for k, v in row.items():
                    if v is None and k.endswith(("_amt", "_amount", "cnt", "count")):
                        warnings.append(
                            {
                                "code": "null_metric",
                                "query_name": name,
                                "message": f"字段 {k} 出现 NULL，可能是聚合无数据",
                            }
                        )
                        break

        return {
            "execution_succeeded": len(errors) == 0 and len(results) > 0,
            "query_results": results,
            "sql_execution_errors": errors,
            "execution_metrics": metrics,
            "data_quality_warnings": warnings,
            "node_trace": [
                trace(
                    "ExecuteSQLNode",
                    ok=len(errors) == 0,
                    queries={k: v["row_count"] for k, v in metrics.items()},
                    errors=[e.get("code") for e in errors],
                    warnings=len(warnings),
                )
            ],
        }

    return node
