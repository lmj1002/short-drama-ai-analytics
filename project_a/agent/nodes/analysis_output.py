"""AnalysisOutputNode —— 结果解读 + 结构化洞察

契约（§7.9）：**只解释已有结果，不重算、不改数值、不虚构原因**。

防幻觉的做法不是靠 prompt 求它别编，而是：
1. 把算好的数值连同格式化文本一起给它，让它只能引用；
2. 生成后跑一次**数字校验**：答案里出现的每个数字必须能在输入数值里找到，
   找不到就打标（`ungrounded_numbers`），进入 trace 和 eval 的幻觉率统计。

这是本项目「幻觉率」指标的实现基础——不依赖人工抽查。
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any

from ..deps import Deps, trace
from ..state import AgentState

SYSTEM = """你是海外短剧运营数据平台的解读助手。你拿到的是已经计算好的指标结果，
任务是把它们翻译成运营能直接看懂的一段话。

输出 JSON：
{
  "insights": [{"type": "finding|comparison|warning", "text": "一句结论"}],
  "final_answer": "给用户的完整回答，2~4 句，先给结论再给依据",
  "suggested_followups": ["用户可能追问的 2~3 个问题"]
}

硬性规则：
1. 只能引用输入里出现的数字，禁止自己计算、换算、四舍五入到别的值。
2. 输入里 current 为 null 时，必须说明「无数据/无法计算」，不能说成 0。
3. 不要编造原因（如「因为周末」「因为某渠道」），除非输入里有对应的对比数据。
4. 不要把相关说成因果。
5. 有数据质量警告时，在 final_answer 末尾用一句话提醒。
6. 若某个指标的 reason 是 tabular_result，它的 details 是一张表（榜单/趋势），
   请按表里的真实行给出结论（如 TOP3 是哪几部剧、数值多少），不要当作「无数据」。
"""


def _collect_values(obj: Any, out: list[float]) -> None:
    """把结果里所有数字收集成 float 列表。

    不再拼字符串集合——字符串比对会把 `0.1591` 和模型写的 `15.91%` 判成两个东西，
    造成大量假阳性。改为「数值 + 相对容差」判定，见 `find_ungrounded_numbers`。

    ⚠️ Decimal 必须单独处理：pymysql 的 SUM/ROUND 返回 Decimal，
    而 `isinstance(Decimal, (int, float))` 是 False —— 漏掉它会让整张表的数字
    都被判成「无源」，幻觉率虚高到 100%。
    """
    if isinstance(obj, bool):
        return
    if isinstance(obj, Decimal):
        out.append(float(obj))
    elif isinstance(obj, (int, float)):
        out.append(float(obj))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _collect_values(k, out)
            _collect_values(v, out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _collect_values(v, out)
    elif isinstance(obj, str):
        for m in re.finditer(r"-?\d+(?:\.\d+)?", obj):
            try:
                out.append(float(m.group(0)))
            except ValueError:
                pass


def find_ungrounded_numbers(text: str, values: list[float], rel_tol: float = 0.02) -> list[str]:
    """答案里的每个数字，必须能在结果里找到「数值上相等」的对应项。

    允许三种等价形态，否则误报率太高、指标失去意义：
      - 原值：0.1591
      - 百分比：15.91%（= 0.1591 × 100）
      - 四舍五入：0.16 / 15.9%（在 2% 相对误差内）
    计数类小整数（1、2、3…）和时间（日期、集数）不参与判定——
    那是叙述用的序数，不是指标值。
    """
    hits: list[str] = []
    for m in re.finditer(r"-?\d+(?:\.\d+)?", text):
        raw = m.group(0)
        try:
            n = float(raw)
        except ValueError:
            continue
        # 小整数（<10 且无小数）视为叙述序号，不判定
        if n == int(n) and abs(n) < 10:
            continue

        matched = False
        for v in values:
            for cand in (v, v * 100, v / 100):
                if cand == 0:
                    if n == 0:
                        matched = True
                        break
                elif abs(n - cand) / abs(cand) <= rel_tol:
                    matched = True
                    break
            if matched:
                break
        if not matched and _is_derived(n, values, rel_tol):
            matched = True
        if not matched:
            hits.append(raw)
    return sorted(set(hits))


def _is_derived(n: float, values: list[float], rel_tol: float) -> bool:
    """答案里允许出现「结果中两数的差」——比如「榜首比第十名高 0.0241」。

    这不是幻觉：它是可复算的派生值，任何读者都能用表里的数字验证。
    完全禁止派生计算会让指标惩罚正常的分析表达，误报率反而更高。
    只认**成对差值**这一种形式，不放开任意运算——否则等于没有约束。
    """
    if len(values) > 200:  # 榜单类结果，两两组合会爆炸，跳过该判定
        return False
    uniq = list(dict.fromkeys(values))
    for i, a in enumerate(uniq):
        for b in uniq[i + 1 :]:
            d = abs(a - b)
            if d == 0:
                continue
            if abs(n - d) / abs(d) <= rel_tol:
                return True
    return False


def build_user_prompt(state: AgentState, deps: Deps) -> str:
    tr = state.get("time_ranges") or {}

    # 表格类结果只带前 30 行，控制上下文成本；截断要显式告知模型
    metric_results = []
    for m in state.get("metric_results") or []:
        item = dict(m)
        details = item.get("details")
        if isinstance(details, list) and len(details) > 30:
            item["details"] = details[:30]
            item["details_truncated"] = f"共 {len(details)} 行，这里只给前 30 行"
        metric_results.append(item)

    payload = {
        "question": state.get("original_query"),
        "time_ranges": tr,
        "metric_results": metric_results,
        "data_quality_warnings": state.get("data_quality_warnings") or [],
        "query_row_counts": {
            k: len(v or []) for k, v in (state.get("query_results") or {}).items()
        },
    }
    return json.dumps(payload, ensure_ascii=False, default=str)


def analysis_output_node(deps: Deps):
    def node(state: AgentState) -> dict[str, Any]:
        data = deps.llm.chat_json(SYSTEM, build_user_prompt(state, deps))
        usage = dict(getattr(deps.llm, "last_usage", {}))

        final_answer = str(data.get("final_answer") or "").strip()
        insights = data.get("insights") or []
        followups = data.get("suggested_followups") or []

        allowed: list[float] = []
        _collect_values(state.get("metric_results") or [], allowed)
        _collect_values(state.get("query_results") or {}, allowed)
        # 时间范围里的日期/年份也会出现在答案中，一并纳入白名单
        _collect_values(state.get("time_ranges") or {}, allowed)
        # 榜单的 N（"前十"里的 10）是查询约束带来的，不是编的
        _collect_values(state.get("query_constraints") or {}, allowed)
        ungrounded = find_ungrounded_numbers(
            final_answer + " " + " ".join(str(i.get("text", "")) for i in insights), allowed
        )

        return {
            "insights": insights,
            "final_answer": final_answer,
            "suggested_followups": [str(x) for x in followups][:3],
            "node_trace": [
                trace(
                    "AnalysisOutputNode",
                    insights=len(insights),
                    ungrounded_numbers=ungrounded,
                    usage=usage,
                )
            ],
        }

    return node
