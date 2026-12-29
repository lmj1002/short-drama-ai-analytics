"""CalcNode —— 确定性计算（不调 LLM）

契约（§7.8）：用代码算，不让模型算数。`null` 与 `0` 必须区分：
- 分母为 0 → `value: None` + `reason: "no_data"`
- 真实值为 0 → `value: 0`

这样下游输出节点不会把「没数据」说成「0」——那是最容易被业务方抓到的错。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from ..deps import trace
from ..state import AgentState


def _num(v: Any) -> float | None:
    if v is None:
        return None
    if isinstance(v, Decimal):
        return float(v)
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _safe_div(a: float | None, b: float | None) -> tuple[float | None, str | None]:
    if a is None or b is None:
        return None, "missing_operand"
    if b == 0:
        return None, "zero_denominator"
    return a / b, None


def _first_row(rows: dict[str, Any], name: str) -> dict[str, Any]:
    data = rows.get(name) or []
    return data[0] if data else {}


def _pick(row: dict[str, Any], *names: str) -> Any:
    """按候选列名取值。

    LLM 生成的别名不固定（charges / charge_popups / charge_cnt 都可能），
    但取值不能靠「猜一个」——所以这里显式给候选列表，命中即返回。
    """
    for n in names:
        if n in row:
            return row[n]
    return None


def _aspect(metric_key: str, results: dict[str, Any], name: str) -> dict[str, Any]:
    """按指标 key 从查询结果里取数并计算。返回 {value, unit, reason, raw}。

    ★ 多行结果（榜单 / 趋势）不是「算一个标量」，而是「一张表」：
      此时 `value` 为 None、`reason` 为 `tabular_result`，行数据放在 `raw`，
      由 AnalysisOutputNode 直接呈现。强行取第一行是错的——榜单只有第 1 名没有意义。
    """
    rows = results.get(name) or []
    if len(rows) > 1:
        return {"value": None, "unit": "", "reason": "tabular_result", "raw": rows}

    row = _first_row(results, name)
    value: float | None = None
    reason: str | None = None

    if metric_key == "roi":
        numerator = (_num(_pick(row, "payment_amount", "pay_amt", "revenue_pay")) or 0) + (
            _num(_pick(row, "ad_revenue", "ad_rev", "rev_amt")) or 0
        )
        spend = _num(_pick(row, "ad_spend", "spend", "cost", "cost_amt"))
        value, reason = _safe_div(numerator, spend)

    elif metric_key == "ad_spend":
        value = _num(_pick(row, "ad_spend", "spend", "cost", "cost_amt"))

    elif metric_key == "new_users":
        value = _num(_pick(row, "new_users", "user_cnt", "users", "cnt"))

    elif metric_key == "revenue":
        value = _num(_pick(row, "revenue", "amount", "total_amount", "pay_amt", "revenue_amt"))

    elif metric_key == "pay_rate":
        value, reason = _safe_div(
            _num(_pick(row, "pay_users", "paid_users")),
            _num(_pick(row, "active_users", "users", "dau")),
        )

    elif metric_key == "completion_rate":
        value, reason = _safe_div(
            _num(_pick(row, "finishers", "finish_users", "completed_users")),
            _num(_pick(row, "viewers", "users", "view_users")),
        )

    elif metric_key == "drama_retention":
        value, reason = _safe_div(
            _num(_pick(row, "reached_users", "ep_viewers", "users", "viewers")),
            _num(_pick(row, "base_users", "ep1_viewers", "first_ep_viewers")),
        )

    elif metric_key == "ctr":
        value, reason = _safe_div(
            _num(_pick(row, "clicks", "click")),
            _num(_pick(row, "exposures", "expo", "exposure")),
        )

    elif metric_key == "popup_cvr":
        value, reason = _safe_div(
            _num(_pick(row, "charges", "charge_popups", "charge_cnt")),
            _num(_pick(row, "opens", "open_popups", "open_cnt")),
        )

    elif metric_key == "instant_charge_share":
        value, reason = _safe_div(
            _num(_pick(row, "instant_charges", "instant_cnt", "instant", "fast_charges", "instant_popups")),
            _num(_pick(row, "charges", "charge_cnt", "total_charges", "charge_popups", "charged_popups")),
        )

    else:
        # 未在注册表里映射的计算：把整行原样带出，交给输出节点解释
        return {"value": None, "unit": "unknown", "reason": "unmapped_metric", "raw": row}

    if value is None and reason is None and not row:
        reason = "no_data"

    return {"value": value, "unit": "", "reason": reason, "raw": row}


def _delta(cur: float | None, prev: float | None) -> dict[str, Any]:
    if cur is None or prev is None:
        return {"abs": None, "pct": None, "reason": "missing_operand"}
    diff = cur - prev
    if prev == 0:
        return {"abs": diff, "pct": None, "reason": "zero_base"}
    return {"abs": diff, "pct": diff / prev}


def calc_node():
    def node(state: AgentState) -> dict[str, Any]:
        results = state.get("query_results") or {}
        plan = state.get("calculation_plan") or []
        metric_results: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = list(state.get("data_quality_warnings") or [])

        for item in plan:
            key = item["metric_key"]
            cur = _aspect(key, results, "current")
            entry: dict[str, Any] = {
                "metric_key": key,
                "metric_name": item.get("metric_name", key),
                "formula_version": item.get("formula_version"),
                "unit": item.get("unit"),
                "current": cur["value"],
                "reason": cur["reason"],
                "details": cur["raw"],
            }

            if "previous" in results:
                prev = _aspect(key, results, "previous")
                entry["previous"] = prev["value"]
                entry["delta"] = _delta(cur["value"], prev["value"])

            if cur["value"] is None and cur["reason"] not in {"tabular_result", "no_data"}:
                warnings.append(
                    {
                        "code": "no_value",
                        "query_name": "current",
                        "message": f"指标 {entry['metric_name']} 无法计算（{cur['reason']}）",
                    }
                )

            metric_results.append(entry)

        succeeded = any(
            m["current"] is not None or m.get("reason") == "tabular_result" for m in metric_results
        )
        if not succeeded:
            errors.append({"code": "no_metric_computed", "message": "所有指标均无法计算"})

        return {
            "calculation_succeeded": succeeded,
            "metric_results": metric_results,
            "calculation_errors": errors,
            "data_quality_warnings": warnings,
            "node_trace": [
                trace(
                    "CalcNode",
                    metrics={m["metric_key"]: m["current"] for m in metric_results},
                    succeeded=succeeded,
                )
            ],
        }

    return node
