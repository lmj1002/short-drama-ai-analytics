"""GenerateSQLNode —— 生成候选 SQL

契约（§7.4）：公式来自受控注册表，LLM 只负责「把口径翻译成 SQL」。

它拿到的输入全部是**已确定**的东西：
- `metric_keys` + `calculation_plan`（含公式与口径备注）
- `dimensions`（已展开成 drama_ids / region_codes / channel_names）
- `time_ranges`（已算好的日期区间，含对比期）

为了避免模型在日期上自由发挥，prompt 里直接给出**字面日期**，并要求在 SQL 中硬编码，
而不是写 `CURDATE() / NOW()` —— mock 数据的窗口是历史日期，用函数会查空。
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..deps import Deps, trace
from ..metric_registry import build_calculation_plan
from ..schema_meta import SCHEMA_PROMPT
from ..state import AgentState

SYSTEM = """你是海外短剧运营数据平台的 SQL 编写器。根据给定的表结构、指标口径、维度和时间范围，
编写只读的 MySQL 5.7 查询。

输出 JSON：
{
  "queries": [
    {"name": "current", "sql": "..."},
    {"name": "previous", "sql": "..."}     // 仅当要求环比时
  ],
  "reasoning": "一句话说明选了哪些表、怎么聚合"
}

硬性规则：
1. 只能使用给定表，字段名必须与表结构一致。
2. 只允许单条 SELECT / WITH 查询；不要 INSERT/UPDATE/DELETE；不要分号分隔多条。
3. 日期必须使用给定的字面日期（'YYYY-MM-DD'），禁止使用 CURDATE()/NOW()/SYSDATE()。
4. ad_spend / ad_revenue 用 report_dt(DATE)；其余表用 event_dt / pay_time / register_time(DATETIME)，
   DATETIME 过滤请写成 >= '开始日' AND < '结束日+1天'。
5. 只统计 payment_order.status = 1。
6. watch_record 的 event_dt 有重复上报，需要去重时按 (user_id, ep_id) 处理。
7. 剧留存按【剧】为最小单位：分母是第 1 集的去重观看人数。
8. 弹框转化率分母必须是 open，不能用 stay_3s。
9. 聚合查询请给列起英文别名，方便后续解读。
10. 不要返回超过 200 行；榜单类必须带 ORDER BY ... LIMIT N。
11. **ROI 类查询一律按渠道分组**（老板看总盘子、投放看分渠道）：
    - 用 user.first_source 归因，NULL 归为「自然流量」单列一行
    - ad_spend / ad_revenue 先各自按 channel_id 聚合，再与充值聚合结果关联，
      不要直接多表 JOIN（ad_spend 每渠道每天多行，会重复累加金额）
    - 自然流量没有投放消耗，ROI 分母为 0 → 输出 NULL，不要写 0
"""


def _strip_fence(sql: str) -> str:
    return re.sub(r"^```(?:sql)?\s*|\s*```$", "", sql.strip(), flags=re.MULTILINE).strip()


def build_user_prompt(state: AgentState) -> str:
    plan = state.get("calculation_plan") or build_calculation_plan(state.get("metric_keys") or [])
    tr = state.get("time_ranges") or {}
    cur = tr.get("current", {})
    prev = tr.get("previous")
    dims = state.get("dimensions") or {}
    cons = state.get("query_constraints") or {}

    plan_text = "\n".join(
        f"- {p['metric_key']}（{p['metric_name']}）公式：{p['formula']}\n"
        f"  口径：{'; '.join(p['caliber_notes'])}"
        for p in plan
    )

    dims_text = {
        k: v
        for k, v in dims.items()
        if k in {"drama_ids", "region_codes", "channel_names", "strategy", "payment_type", "ep_sort"}
    }

    window_text = (
        f"本期：{cur.get('start')} ~ {cur.get('end')}\n"
        + (f"对比期：{prev.get('start')} ~ {prev.get('end')}\n" if prev else "无需对比期\n")
    )

    return f"""【表结构】
{SCHEMA_PROMPT}

【指标口径】
{plan_text}

【查询维度（已解析为真实取值）】
{json.dumps(dims_text, ensure_ascii=False)}

【时间范围】
{window_text}
【查询约束】
{json.dumps(cons, ensure_ascii=False)}

【用户问题】
{state.get('normalized_query') or state.get('original_query')}

【澄清记录】
{json.dumps(state.get('clarification_history') or [], ensure_ascii=False)}
"""


def generate_sql_node(deps: Deps):
    def node(state: AgentState) -> dict[str, Any]:
        plan = state.get("calculation_plan") or build_calculation_plan(state.get("metric_keys") or [])
        data = deps.llm.chat_json(SYSTEM, build_user_prompt(state))
        usage = dict(getattr(deps.llm, "last_usage", {}))

        queries = []
        for q in data.get("queries") or []:
            sql = _strip_fence(str(q.get("sql", "")))
            if not sql:
                continue
            queries.append({"name": str(q.get("name") or f"q{len(queries) + 1}"), "sql": sql})

        if not queries:
            return {
                "calculation_plan": plan,
                "generated_queries": [],
                "sql_generation_error": {
                    "code": "no_sql_generated",
                    "message": "模型没有产出 SQL",
                    "raw": data,
                },
                "node_trace": [trace("GenerateSQLNode", ok=False, usage=usage)],
            }

        tables: list[str] = []
        for q in queries:
            for m in re.finditer(r"\b(?:from|join)\s+`?([a-zA-Z_][a-zA-Z0-9_]*)`?", q["sql"], re.IGNORECASE):
                if m.group(1).lower() not in tables:
                    tables.append(m.group(1).lower())

        return {
            "calculation_plan": plan,
            "generated_queries": queries,
            "selected_tables": tables,
            "sql_generation_error": None,
            "node_trace": [
                trace(
                    "GenerateSQLNode",
                    queries=[q["name"] for q in queries],
                    tables=tables,
                    reasoning=str(data.get("reasoning", ""))[:200],
                    usage=usage,
                )
            ],
        }

    return node
