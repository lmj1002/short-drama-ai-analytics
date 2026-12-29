"""RepairSQLNode —— 修复 SQL

契约（§7.6）：只修 SQL，不改变指标口径；每次进入都让 `sql_retry_count + 1`，
超过上限由路由送到 ErrorOutputNode。

修复输入必须是**结构化的错误**（validation 错误或数据库错误码），不是日志文本 ——
这样模型知道改哪里。修复后覆盖 `generated_queries`，历史写进 `sql_attempt_history`。
"""

from __future__ import annotations

import re
from typing import Any

from ..deps import Deps, trace
from ..schema_meta import SCHEMA_PROMPT
from ..state import AgentState

SYSTEM = """你是 MySQL SQL 修复器。给定失败的 SQL 和结构化错误，输出修复后的 SQL。

输出 JSON：
{"queries": [{"name": "current", "sql": "..."}, {"name": "previous", "sql": "..."}],
 "fix_note": "一句话说明改了什么"}

规则：
1. 保持原查询的业务口径不变，只修语法、字段、表名、日期写法、缺失的过滤条件。
2. 不能新增原始意图里没有的指标或维度。
3. 日期必须用字面值（'YYYY-MM-DD'），禁止 CURDATE()/NOW()。
4. 只能使用给定的表；只允许单条 SELECT。
5. 如果错误本身表明「口径不成立」（例如表里没有这个字段），也要尽量用等价写法实现，
   并在 fix_note 里说明。
"""


def _strip_fence(sql: str) -> str:
    return re.sub(r"^```(?:sql)?\s*|\s*```$", "", sql.strip(), flags=re.MULTILINE).strip()


def build_user_prompt(state: AgentState) -> str:
    errors = list(state.get("sql_validation_errors") or []) + list(state.get("sql_execution_errors") or [])
    tr = state.get("time_ranges") or {}
    cur = tr.get("current", {})
    prev = tr.get("previous")

    return f"""【表结构】
{SCHEMA_PROMPT}

【失败的 SQL】
{chr(10).join(f'-- {q["name"]}' + chr(10) + q["sql"] + chr(10) for q in state.get("generated_queries") or [])}

【错误】
{chr(10).join(f'- [{e.get("code")}] {e.get("message", "")} {e.get("hint", "")} (query={e.get("query_name", "?")})' for e in errors)}

【时间范围】
本期：{cur.get('start')} ~ {cur.get('end')}
{f"对比期：{prev.get('start')} ~ {prev.get('end')}" if prev else ""}

【用户问题】
{state.get('normalized_query') or state.get('original_query')}
"""


def repair_sql_node(deps: Deps):
    def node(state: AgentState) -> dict[str, Any]:
        attempt = state.get("sql_retry_count", 0) + 1
        errors = list(state.get("sql_validation_errors") or []) + list(
            state.get("sql_execution_errors") or []
        )

        data = deps.llm.chat_json(SYSTEM, build_user_prompt(state))
        usage = dict(getattr(deps.llm, "last_usage", {}))

        queries = []
        for q in data.get("queries") or []:
            sql = _strip_fence(str(q.get("sql", "")))
            if sql:
                queries.append({"name": str(q.get("name") or f"q{len(queries) + 1}"), "sql": sql})

        if not queries:
            queries = list(state.get("generated_queries") or [])

        return {
            "generated_queries": queries,
            "sql_retry_count": attempt,
            # 修复后必须重新校验，所以清掉上一轮的结论
            "sql_valid": False,
            "validated_queries": [],
            "sql_validation_errors": [],
            "sql_execution_errors": [],
            "sql_attempt_history": [
                {
                    "attempt": attempt,
                    "input_sql": [q.get("sql") for q in state.get("generated_queries") or []],
                    "errors": errors,
                    "fixed_sql": [q.get("sql") for q in queries],
                    "fix_note": str(data.get("fix_note", "")),
                }
            ],
            "node_trace": [trace("RepairSQLNode", attempt=attempt, errors=len(errors), usage=usage)],
        }

    return node
