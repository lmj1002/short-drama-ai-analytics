"""ValidateSQLNode —— SQL 静态校验（确定性代码，不调 LLM）

契约（§7.5）：只检查，不修改。检查项：

1. **安全性**：单条 SELECT、无写操作、只碰白名单表（`db.check_sql_safety`）
2. **日期安全**：禁止 CURDATE()/NOW()/SYSDATE() —— mock 数据是历史窗口，
   用函数会静默查空，这是本项目最隐蔽的一类 bug，单独列为一条规则。
3. **业务一致性**：
   - 引用 payment_order 的金额统计必须带 status 过滤（否则把失败单算进来）
   - 弹框转化率类查询不能拿 stay_3s 当分母
   - 榜单类必须有 LIMIT

每条错误都带 `code + message + hint`，RepairSQLNode 直接拿它当修复输入。
"""

from __future__ import annotations

import re
from typing import Any

from ..db import check_sql_safety
from ..deps import trace
from ..state import AgentState

_DATE_FN = re.compile(r"\b(curdate|now|sysdate|current_date|current_timestamp)\s*\(\s*\)", re.IGNORECASE)


def _business_checks(sql: str) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    low = sql.lower()

    if "payment_order" in low and "amount" in low and not re.search(r"status\s*=\s*1", low):
        errors.append(
            {
                "code": "missing_status_filter",
                "message": "统计 payment_order 金额时缺少 status = 1 过滤",
                "hint": "失败单占比约 3%，不加过滤会高估收入",
            }
        )

    # 弹窗转化率：分母必须是 open
    if "unlock_popup_event" in low and "charge" in low:
        has_stay_denominator = re.search(
            r"/\s*\(?\s*select[^;]*?event_type\s*=\s*['\"]stay_3s['\"]", low, re.S
        )
        if has_stay_denominator:
            errors.append(
                {
                    "code": "wrong_popup_denominator",
                    "message": "弹框转化率的分母用了 stay_3s",
                    "hint": "分母必须是 open；stay_3s 是观察指标，会把秒充用户当无效曝光",
                }
            )

    if re.search(r"\b(order\s+by)\b", low) and not re.search(r"\blimit\s+\d+", low):
        # 聚合后只有几行的查询不算问题，只在出现 order by 却无 limit 时提示
        errors.append(
            {
                "code": "missing_limit",
                "message": "ORDER BY 缺少 LIMIT 限制",
                "hint": "榜单类查询必须带 LIMIT，避免返回大量明细",
            }
        )

    return errors


def _date_function_check(sql: str) -> list[dict[str, Any]]:
    hits = sorted({m.group(1).lower() for m in _DATE_FN.finditer(sql)})
    if not hits:
        return []
    return [
        {
            "code": "forbidden_date_function",
            "message": f"SQL 使用了 {', '.join(hits)}",
            "hint": "请改用提示里给定的字面日期区间",
        }
    ]


def _dimension_checks(sql: str, dims: dict[str, Any], time_ranges: dict[str, Any]) -> list[dict[str, Any]]:
    """校验「已解析的维度」是否真的进了 SQL。

    这是本项目最容易出现的一类静默错误：ParseIntent 正确识别出
    「Google 和 Meta」，GenerateSQL 却写了一条不带宽度的全渠道查询——
    SQL 跑得通、结果看着也对，只是答非所问。
    """
    errors: list[dict[str, Any]] = []
    low = sql.lower()

    channels = dims.get("channel_names") or []
    if channels and not re.search(r"channel_id\s+in\s*\(", low):
        missing = [c for c in channels if c.lower() not in low]
        if len(missing) == len(channels):
            errors.append(
                {
                    "code": "missing_channel_filter",
                    "message": f"问题限定渠道 {channels}，但 SQL 没有按渠道过滤",
                    "hint": "请加 WHERE channel_id IN (...)",
                }
            )

    regions = dims.get("region_codes") or []
    if regions and not re.search(r"region\s+in\s*\(", low):
        missing = [r for r in regions if r.lower() not in low]
        if len(missing) == len(regions):
            errors.append(
                {
                    "code": "missing_region_filter",
                    "message": f"问题限定地区 {regions}，但 SQL 没有按地区过滤",
                    "hint": "请加 WHERE region IN (...)",
                }
            )

    drama_ids = dims.get("drama_ids") or []
    if drama_ids and not re.search(r"drama_id\s*(=|in)\s*", low):
        errors.append(
            {
                "code": "missing_drama_filter",
                "message": f"问题限定了剧 {drama_ids}，但 SQL 没有按 drama_id 过滤",
                "hint": "请加 WHERE drama_id IN (...)",
            }
        )

    # 注意：这里不能靠 SQL 文本里有没有 "previous" 判断——那是**查询名**，不在 SQL 里。
    # 正确的检查点在 node 里：看 state.generated_queries 的 name 列表。
    return errors


def validate_sql_node():
    def node(state: AgentState) -> dict[str, Any]:
        errors: list[dict[str, Any]] = []
        validated: list[dict[str, Any]] = []
        dims = state.get("dimensions") or {}
        time_ranges = state.get("time_ranges") or {}

        for q in state.get("generated_queries") or []:
            sql = q.get("sql", "")
            q_errors: list[dict[str, Any]] = []

            safety = check_sql_safety(sql)
            if not safety.ok:
                q_errors.extend(safety.errors)

            q_errors.extend(_date_function_check(sql))
            q_errors.extend(_business_checks(sql))
            # 维度校验只对 current 查询做（previous 是另一个时间窗，维度应当一致）
            if q.get("name") != "previous":
                q_errors.extend(_dimension_checks(sql, dims, time_ranges))

            if q_errors:
                errors.extend({"query_name": q.get("name"), **e} for e in q_errors)
            else:
                validated.append({**q, "tables": safety.tables})

        # 用户没要环比，却生成了 previous 查询 → 直接丢弃那条（不算错，
        # 只是多余；丢弃比报错更合理，因为 current 本身是对的）
        if not time_ranges.get("compare"):
            dropped = [q["name"] for q in validated if q.get("name") == "previous"]
            if dropped:
                validated = [q for q in validated if q.get("name") != "previous"]

        sql_valid = len(errors) == 0 and len(validated) > 0

        return {
            "sql_valid": sql_valid,
            "validated_queries": validated if sql_valid else [],
            "sql_validation_errors": errors,
            "node_trace": [
                trace(
                    "ValidateSQLNode",
                    valid=sql_valid,
                    error_codes=[e["code"] for e in errors],
                    validated_queries=[q["name"] for q in validated],
                )
            ],
        }

    return node
