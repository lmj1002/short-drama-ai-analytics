"""ParseIntentNode —— 意图解析

只做「把用户的话变成结构化意图」这一件事：

- 识别指标 `metric_keys`（必须映射到受控注册表，认不出就进 `unresolved_items`）
- 识别维度 `dimensions`（地区 / 渠道 / 剧名 / 策略 / 集序）
- 识别时间窗口 `time_ranges`
- 识别查询形态 `query_constraints`（top_n / trend / detail…）

**不生成公式、不生成 SQL、不做澄清**（契约见 §7.1）。

维度值允许来自用户原话（如「中东」「抖音」），但 SQL 里必须落到真实取值，
所以这里顺带把「中东 → AE,SA,QA」这类别名映射喂给模型，减少它自己乱猜。
"""

from __future__ import annotations

from typing import Any

from ..deps import Deps, trace
from ..metric_registry import list_metrics
from ..schema_meta import compact_schema, data_directory
from ..state import AgentState
from ..time_utils import build_time_ranges

SYSTEM = """你是海外短剧运营数据平台的意图解析器。任务是把运营/投放人员的自然语言问题，
解析成结构化 JSON。你不写 SQL，不写公式。

只输出 JSON，字段如下：
{
  "normalized_query": "把问题改写成一个完整、无指代的书面问题",
  "metric_keys": ["从指标清单里选的 key，可多选；认不出就留空"],
  "metric_raw": ["用户原话里的指标说法，用于澄清时回显"],
  "dimensions": {
    "region": ["国家代码或用户原话，如 中东/欧洲/US"] | null,
    "channel": ["AppLovin/Google/Meta/TikTok 或用户原话，如 抖音/巨量"] | null,
    "drama": ["剧名或编号，如 D005 / 厉少的心尖宠"] | null,
    "strategy": ["S01"~"S05"] | null,
    "payment_type": ["single_ep/vip_month 等"] | null,
    "ep_sort": 10 | null
  },
  "time_window": {"type": "relative", "preset": "this_week|last_week|yesterday|last_3d|last_7d|last_30d"}
               或 {"type": "range", "start": "YYYY-MM-DD", "end": "YYYY-MM-DD"}
               或 {"type": "none"},
  "compare": true|false,
  "query_constraints": {"top_n": 10 | null, "trend": false, "unit": "day|week", "sort_by": null},
  "unresolved_items": [{"field": "metric|time|region", "reason": "为什么不确定", "options": ["候选1","候选2"]}],
  "intent_type": "data_query|caliber_question|anomaly_check|smalltalk"
}

规则：
1. metric_keys 只能来自给定指标清单的 key，不要自造。
2. 用户的说法有歧义且会改变结果时，必须放进 unresolved_items，不要猜。
3. 问题里没有时间信息时 time_window 填 {"type":"none"}，不要自己编。
4. 「这周」「上周」「最近三天」「昨天」走 relative；只有用户给了明确日期区间才用 range。
5. 「环比」「比上周」「和上一波比」时 compare 为 true。
"""


def _region_alias_map(db) -> dict[str, list[str]]:
    """业务上的地区别名 → 真实 region 代码。取值来自数据库，不硬编码全表。"""
    try:
        rows = db.fetch_all("SELECT DISTINCT region FROM user ORDER BY region")
    except Exception:
        return {}
    codes = {r["region"] for r in rows if r.get("region")}
    groups = {
        "中东": {"AE", "SA", "QA"},
        "东南亚": {"ID", "PH"},
        "欧美": {"US", "GB", "DE", "FR", "ES"},
        "欧洲": {"GB", "DE", "FR", "ES"},
        "拉美": {"BR", "MX"},
        "北美": {"US"},
    }
    return {name: sorted(members & codes) for name, members in groups.items() if members & codes}


def build_user_prompt(state: AgentState, deps: Deps) -> str:
    metrics = "\n".join(f"- {m['key']}: {m['name']}（{m['aliases']}）" for m in list_metrics())
    regions = _region_alias_map(deps.db)
    region_text = "\n".join(f"- {k} → {','.join(v)}" for k, v in regions.items()) or "- （无）"

    clarify_ctx = ""
    if state.get("clarification_answer"):
        clarify_ctx = (
            "\n【上一轮澄清】\n"
            f"问：{state.get('clarification_question', '')}\n"
            f"答：{state.get('clarification_answer')}\n"
            f"请结合这个回答重新解析。原问题：{state.get('original_query')}\n"
        )

    return f"""【今天】{deps.anchor_date.isoformat()}

{data_directory(deps.anchor_date)}

【指标清单】
{metrics}

【地区别名】
{region_text}

【可用表（只看列名）】
{compact_schema()}
{clarify_ctx}
【用户问题】
{state.get('original_query', '')}
"""


def parse_intent_node(deps: Deps):
    valid_keys = {m["key"] for m in list_metrics()}

    def node(state: AgentState) -> dict[str, Any]:
        data = deps.llm.chat_json(SYSTEM, build_user_prompt(state, deps))
        usage = dict(getattr(deps.llm, "last_usage", {}))

        raw_keys = data.get("metric_keys") or []
        metric_keys = [k for k in raw_keys if k in valid_keys]
        unknown_metrics = [k for k in raw_keys if k not in valid_keys]

        time_ranges = build_time_ranges(
            data.get("time_window"), bool(data.get("compare")), deps.anchor_date
        )

        unresolved = list(data.get("unresolved_items") or [])
        for k in unknown_metrics:
            unresolved.append(
                {
                    "field": "metric",
                    "reason": f"指标 {k} 不在受控注册表中",
                    "options": sorted(valid_keys),
                }
            )

        dims = {k: v for k, v in (data.get("dimensions") or {}).items() if v not in (None, [], "")}

        return {
            "normalized_query": data.get("normalized_query") or state.get("original_query", ""),
            "intent_type": str(data.get("intent_type") or "data_query"),
            "metric_keys": metric_keys,
            "dimensions": dims,
            "time_ranges": time_ranges,
            "query_constraints": data.get("query_constraints") or {},
            "unresolved_items": unresolved,
            # 澄清回答用掉即清空，避免下一轮重复带进上下文
            "clarification_answer": "",
            "node_trace": [
                trace(
                    "ParseIntentNode",
                    intent_type=data.get("intent_type"),
                    metric_keys=metric_keys,
                    dimensions=dims,
                    time_ranges=time_ranges,
                    unresolved=len(unresolved),
                    usage=usage,
                )
            ],
        }

    return node
