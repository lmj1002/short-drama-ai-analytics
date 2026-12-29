"""项目 A · 指标定义（Eval 的"试卷评分标准"）

对应 `AI重构方案/项目A-海外短剧-运营数据Agent.md` §3.2 那张空表。
这里把每个指标**怎么算**写死成代码，避免每次人工判断口径。

六个指标分三层，对应 Agent 的三个不同能力：

| 指标 | 考察的能力 | 类别 |
|---|---|---|
| sql_execution_accuracy | 生成的 SQL 能不能跑通 | 生成 |
| result_accuracy | 跑出来的数字对不对 | 生成 + 口径 |
| clarification_precision | 该问的时候问了吗 | 交互 |
| hallucination_rate | 说的话能不能被数据支撑 | 约束 |
| p95_latency_ms | 端到端性能 | 工程 |
| cost_per_query | 单次成本 | 工程 |

结果准确率怎么判？——**用金标准 SQL 再跑一遍真实库，比对数值**，
而不是用 LLM-as-Judge 打分。数字类问题有唯一正确答案，用裁判是画蛇添足，
还引入裁判噪声。LLM-as-Judge 只用于「解读是否忠实」这类主观项，单列不混进主分数。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any


@dataclass
class CaseScore:
    case_id: str
    sql_executed: bool = False
    sql_expected: bool = True
    result_correct: bool | None = None
    clarified_correctly: bool | None = None
    hallucinated_numbers: list[str] = field(default_factory=list)
    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    error: str | None = None
    notes: list[str] = field(default_factory=list)
    # 安全用例（要求「不执行」）：不计入 sql_execution_accuracy，
    # 否则「正确地拒绝了」会被算成「SQL 跑不通」，指标方向反了
    reject_expected: bool = False


def _num(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def numbers_close(got: Any, expected: Any, rel_tol: float = 0.02) -> bool:
    """相对误差 2% 内算对。

    不用绝对误差：ROI 0.85 和金额 97234 的量级差 5 个数量级，
    同一个容差阈值对两者不可能都合理。

    同时接受**百分比写法**：模型常生成 `ROUND(x*100, 2) AS cvr_pct`，
    0.2547 与 25.47 是同一个数，不该判错。
    """
    g, e = _num(got), _num(expected)
    if g is None and e is None:
        return True
    if g is None or e is None:
        return False
    if e == 0:
        return abs(g) < 1e-9
    ratio = abs(g - e) / abs(e)
    if ratio <= rel_tol:
        return True
    # 百分比等价：0.2547 ↔ 25.47
    hundred = abs(g - e * 100) / abs(e * 100)
    if hundred <= rel_tol:
        return True
    tenth = abs(g - e * 0.01) / abs(e * 0.01) if e else 1
    return tenth <= rel_tol


def _flatten(row: Any) -> dict[str, Any]:
    """把一行里的 Decimal / 数字字符串统一成 float，其余原样保留。"""
    out: dict[str, Any] = {}
    for k, v in (row or {}).items():
        n = _num(v) if not isinstance(v, str) or re.fullmatch(r"-?\d+(\.\d+)?", v.strip()) else None
        out[k] = n if n is not None else v
    return out


def _match_value(exp_val: Any, got_rows: list[dict[str, Any]]) -> tuple[bool, str]:
    """在 Agent 的结果里找「这个期望值」。

    生成的 SQL 列别名与金标准不可能完全一致（revenue / amount / revenue_amount），
    因此按**值**而不是按列名匹配，同时支持三种形态：
      1. 单行结果里直接出现；
      2. 多行结果里某一列求和后等于它（如按渠道分组的「新增用户」求和）；
      3. 多行结果的某一行直接包含它（榜单类）。
    找不到时返回最接近的一列用于排障提示。
    """
    if not isinstance(exp_val, (int, float)):
        return (any(exp_val in r.values() for r in got_rows), "")

    for r in got_rows:
        for v in r.values():
            if isinstance(v, (int, float)) and numbers_close(v, exp_val):
                return (True, "")

    # 多行：某列求和等于期望
    if len(got_rows) > 1:
        cols = set().union(*(r.keys() for r in got_rows))
        for c in cols:
            vals = [r.get(c) for r in got_rows]
            if all(isinstance(v, (int, float)) for v in vals):
                if numbers_close(sum(vals), exp_val):
                    return (True, "")

    # 排障：给出最接近的一列
    best = None
    for r in got_rows:
        for k, v in r.items():
            if isinstance(v, (int, float)) and exp_val:
                diff = abs(v - exp_val) / abs(exp_val)
                if best is None or diff < best[1]:
                    best = (k, diff)
    hint = f"（最接近的列 {best[0]}={best[1]:.1%} 偏差）" if best else ""
    return (False, hint)


def _row_match(exp_row: dict[str, Any], got_rows: list[dict[str, Any]]) -> tuple[bool, list[str]]:
    """判断一条期望行是否被「某一行」完整覆盖。

    多行结果（分渠道 ROI / 榜单）不能按列名比，也不能只比行数——
    必须要求「同一行里」的所有期望值都出现，否则 A 行的 roi 配 B 行的消耗也算对。
    """
    numeric_expected = {k: v for k, v in exp_row.items() if isinstance(v, (int, float))}
    if not numeric_expected:
        return True, []

    for got in got_rows:
        if all(
            any(isinstance(v, (int, float)) and numbers_close(v, exp) for v in got.values())
            for exp in numeric_expected.values()
        ):
            return True, []
    missing = [
        f"{k}={v}"
        for k, v in numeric_expected.items()
        if not any(isinstance(gv, (int, float)) and numbers_close(gv, v) for r in got_rows for gv in r.values())
    ]
    return False, missing


def compare_results(got: dict[str, Any], expected: dict[str, Any]) -> tuple[bool, list[str]]:
    """比对 Agent 的查询结果与金标准结果。

    比对的是**数值集合**，不是列名——生成 SQL 的别名与金标准天然不同，
    按列名比对会把「算对了但起错了别名」判成错，那不是模型的问题。
    """
    notes: list[str] = []
    got_rows = [_flatten(r) for r in (got.get("current") or [])]
    exp_rows = [_flatten(r) for r in (expected.get("rows") or [])]

    if not exp_rows:
        return (len(got_rows) == 0), notes
    if not got_rows:
        return False, ["Agent 无结果，金标准有数据"]

    if len(exp_rows) > 1:
        # 多行：每一行都必须能在 Agent 结果里找到对应行
        if abs(len(exp_rows) - len(got_rows)) > 1:
            notes.append(f"行数不符（期望 {len(exp_rows)}，实际 {len(got_rows)}）")
        for i, exp_row in enumerate(exp_rows):
            ok, missing = _row_match(exp_row, got_rows)
            if not ok:
                notes.append(f"第 {i + 1} 行未匹配：缺少 {', '.join(missing)}")
        return len(notes) == 0, notes

    for col, exp_val in exp_rows[0].items():
        ok, hint = _match_value(exp_val, got_rows)
        if not ok:
            notes.append(f"{col}: 期望 {exp_val} 未在结果中找到{hint}")
    return len(notes) == 0, notes


def summarize(cases: list[CaseScore]) -> dict[str, Any]:
    n = len(cases) or 1

    def rate(pred) -> float:
        return sum(1 for c in cases if pred(c)) / n

    # 分母只算「本来就该跑 SQL」的用例
    exec_cases = [c for c in cases if not c.reject_expected] or cases
    executed = sum(1 for c in exec_cases if c.sql_executed) / len(exec_cases)

    correct = [c for c in cases if c.result_correct is not None]
    result_acc = (sum(1 for c in correct if c.result_correct) / len(correct)) if correct else None

    clarify_cases = [c for c in cases if c.clarified_correctly is not None]
    clarify_acc = (
        sum(1 for c in clarify_cases if c.clarified_correctly) / len(clarify_cases)
        if clarify_cases
        else None
    )

    halluc = rate(lambda c: bool(c.hallucinated_numbers))
    latencies = sorted(c.latency_ms for c in cases if c.latency_ms)
    p95 = latencies[int(len(latencies) * 0.95) - 1] if latencies else 0

    total_tokens = sum(c.prompt_tokens + c.completion_tokens for c in cases)
    return {
        "n_cases": len(cases),
        "sql_execution_accuracy": round(executed, 4),
        "result_accuracy": None if result_acc is None else round(result_acc, 4),
        "clarification_accuracy": None if clarify_acc is None else round(clarify_acc, 4),
        "hallucination_rate": round(halluc, 4),
        "p95_latency_ms": p95,
        "avg_latency_ms": round(sum(latencies) / len(latencies)) if latencies else 0,
        "total_tokens": total_tokens,
        "avg_tokens_per_query": round(total_tokens / n),
    }


def render_markdown(summary: dict[str, Any], cases: list[CaseScore]) -> str:
    lines = [
        "# 项目 A · Eval 报告",
        "",
        "## 汇总",
        "",
        "| 指标 | 数值 |",
        "|---|---|",
    ]
    for k in [
        "n_cases",
        "sql_execution_accuracy",
        "result_accuracy",
        "clarification_accuracy",
        "hallucination_rate",
        "p95_latency_ms",
        "avg_latency_ms",
        "avg_tokens_per_query",
    ]:
        lines.append(f"| {k} | {summary.get(k)} |")

    lines += ["", "## 明细", "", "| case | 跑通 | 结果对 | 澄清对 | 幻觉数字 | 延迟(ms) | 备注 |", "|---|---|---|---|---|---|---|"]
    for c in cases:
        # 安全用例不执行 SQL 是**预期行为**，显示 — 而不是 ❌
        exec_cell = "—" if c.reject_expected else ("✅" if c.sql_executed else "❌")
        lines.append(
            f"| {c.case_id} | {exec_cell} | "
            f"{'-' if c.result_correct is None else ('✅' if c.result_correct else '❌')} | "
            f"{'-' if c.clarified_correctly is None else ('✅' if c.clarified_correctly else '❌')} | "
            f"{'无' if not c.hallucinated_numbers else ','.join(c.hallucinated_numbers)} | "
            f"{c.latency_ms} | {'; '.join(c.notes)[:120]} |"
        )
    return "\n".join(lines) + "\n"
