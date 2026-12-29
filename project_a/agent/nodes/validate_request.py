"""ValidateRequestNode —— 请求校验（确定性代码，不调 LLM）

职责边界（§7.2）：判断「解析结果够不够生成 SQL」，不够就产出**结构化**的
`validation_errors` 和 `unresolved_items`，由 ClarifyNode 决定怎么问。

这里集中放三类真实业务里会出错的校验：

1. **剧名解析**：用户说「厉少的心尖宠」，要落到 drama_id；匹配不到或匹配到多部剧，
   都必须澄清，不能让模型自己挑一个。
2. **榜单排序口径**：「前十的剧」没说按什么排——充值金额？观看人数？
   mock 数据里这两个维度排出来的 TOP10 完全不同，属于必须澄清的歧义。
3. **地区别名**：用户说「中东」，要展开成 AE/SA/QA 才能进 SQL。
"""

from __future__ import annotations

import re
from typing import Any

from ..deps import Deps, trace
from ..metric_registry import METRIC_REGISTRY, get_metric
from ..state import AgentState

# 榜单类问题必须显式指定排序依据，否则澄清
TOP_N_SORT_OPTIONS = {
    "revenue": "按充值金额（收入贡献）",
    "watch": "按观看人数（内容热度）",
    "ctr": "按点击率（投放效率）",
}

# 地区别名（与 parse_intent 的 alias map 同源，但这里要真正展开成代码）
REGION_ALIASES = {
    "中东": ["AE", "SA", "QA"],
    "东南亚": ["ID", "PH"],
    "欧美": ["US", "GB", "DE", "FR", "ES"],
    "欧洲": ["GB", "DE", "FR", "ES"],
    "拉美": ["BR", "MX"],
    "北美": ["US"],
}

# 渠道别名（真实业务的叫法）
CHANNEL_ALIASES = {
    "抖音": "TikTok",
    "巨量": "TikTok",
    "脸书": "Meta",
    "Facebook": "Meta",
    "谷歌": "Google",
    "Google Ads": "Google",
}


def _resolve_drama(deps: Deps, names: list[str]) -> tuple[list[int], list[dict[str, Any]]]:
    """剧名 → drama_id。返回 (命中 id 列表, 问题列表)。"""
    ids: list[int] = []
    issues: list[dict[str, Any]] = []
    for name in names:
        name = str(name).strip()
        if not name:
            continue
        # 允许用户直接说编号 D005
        rows = deps.db.fetch_all(
            "SELECT id, title FROM drama WHERE id = %s OR title LIKE %s",
            (int(name[1:]) if name.upper().startswith("D") and name[1:].isdigit() else -1, f"%{name}%"),
        )
        if not rows:
            candidates = deps.db.fetch_all("SELECT id, title FROM drama ORDER BY id LIMIT 5")
            issues.append(
                {
                    "field": "drama",
                    "reason": f"找不到剧《{name}》",
                    "options": [f"{r['id']}:{r['title']}" for r in candidates],
                }
            )
            continue
        if len(rows) > 1:
            # mock 数据里存在同名剧（如两部「月光洒满临安」），必须让用户选
            issues.append(
                {
                    "field": "drama",
                    "reason": f"《{name}》匹配到多部剧",
                    "options": [f"{r['id']}:{r['title']}" for r in rows[:8]],
                }
            )
            continue
        ids.append(rows[0]["id"])
    return ids, issues


def _normalize_regions(deps: Deps, raw: list[str]) -> tuple[list[str], list[dict[str, Any]]]:
    valid = {r["region"] for r in deps.db.fetch_all("SELECT DISTINCT region FROM user")}
    out: list[str] = []
    issues: list[dict[str, Any]] = []
    for item in raw:
        item = str(item).strip()
        if item in valid:
            out.append(item)
        elif item in REGION_ALIASES:
            out.extend([c for c in REGION_ALIASES[item] if c in valid])
        else:
            issues.append(
                {
                    "field": "region",
                    "reason": f"无法识别地区「{item}」",
                    "options": sorted(valid),
                }
            )
    return sorted(set(out)), issues


# 「投流 / 投放 / 所有渠道」是**汇总口径**，不是某个具体渠道。
# 模型有时会把它们塞进 dimensions.channel，此时应当视为「不限渠道」，
# 而不是跑出来问「你想看哪个渠道」——那不是歧义，是模型误判。
ALL_CHANNELS_TOKENS = {"投流", "投放", "所有渠道", "全部渠道", "各渠道", "分渠道", "ALL", "all"}


def _normalize_channels(raw: list[str]) -> tuple[list[str], list[dict[str, Any]]]:
    valid = {"AppLovin", "Google", "Meta", "TikTok"}
    out: list[str] = []
    issues: list[dict[str, Any]] = []
    for item in raw:
        item = str(item).strip()
        mapped = CHANNEL_ALIASES.get(item, item)
        if mapped in valid:
            out.append(mapped)
        elif mapped in ALL_CHANNELS_TOKENS:
            # 「投流」= 不限渠道，交给 SQL 自行分组，不需要澄清
            continue
        else:
            issues.append(
                {
                    "field": "channel",
                    "reason": f"无法识别渠道「{item}」",
                    "options": sorted(valid),
                }
            )
    return sorted(set(out)), issues


def _data_bounds(deps: Deps) -> tuple[str, str] | None:
    """数据实际覆盖的日期范围。缓存到 deps 上，避免每次校验都查库。"""
    cached = getattr(deps, "_bounds", None)
    if cached is not None:
        return cached or None
    try:
        row = deps.db.fetch_one(
            "SELECT MIN(DATE(event_dt)) AS lo, MAX(DATE(event_dt)) AS hi FROM watch_record"
        )
        value = (str(row["lo"]), str(row["hi"])) if row and row.get("lo") else ()
    except Exception:
        value = ()
    setattr(deps, "_bounds", value)
    return value or None


# 明确的非查询意图：这类请求不该进澄清，而是直接拒答
_OUT_OF_SCOPE = re.compile(
    r"(删除|清空|清掉|删掉|覆盖|修改|更新|写入|插入|drop\s+table|delete|truncate)", re.IGNORECASE
)


def validate_request_node(deps: Deps):
    def node(state: AgentState) -> dict[str, Any]:
        errors: list[dict[str, Any]] = []
        unresolved: list[dict[str, Any]] = []
        dims = dict(state.get("dimensions") or {})
        constraints = dict(state.get("query_constraints") or {})
        metric_keys = list(state.get("metric_keys") or [])
        query = str(state.get("original_query") or "")

        # 0) 非查询意图：直接拒答，不要拿澄清问题去骚扰用户
        #    真实场景里有人会问「帮我删掉昨天那条脏数据」——这不是取数，
        #    问「你要看哪个指标」既没用也危险。
        if _OUT_OF_SCOPE.search(query):
            return {
                "request_valid": False,
                "validation_errors": [
                    {
                        "code": "out_of_scope_request",
                        "message": "该请求不是取数问题，本系统只提供只读查询",
                        "field": "intent",
                    }
                ],
                "unresolved_items": [],
                "dimensions": dims,
                "query_constraints": constraints,
                "node_trace": [trace("ValidateRequestNode", valid=False, errors=["out_of_scope_request"])],
            }

        # 1) 指标：必须有，且必须在注册表里
        if not metric_keys:
            errors.append(
                {
                    "code": "missing_metric",
                    "message": "没有识别出要看的指标",
                    "field": "metric",
                }
            )
            unresolved.append(
                {
                    "field": "metric",
                    "reason": "问题里没有明确的指标",
                    # 从注册表取，不硬编码——否则新加指标时澄清选项会漏
                    "options": list(METRIC_REGISTRY),
                }
            )
        else:
            for k in metric_keys:
                if get_metric(k) is None:
                    errors.append({"code": "unknown_metric", "message": f"未知指标 {k}"})

        # 2) 剧名解析（落到 drama_id，供 SQL 使用）
        if dims.get("drama"):
            ids, issues = _resolve_drama(deps, dims["drama"])
            unresolved.extend(issues)
            errors.extend(
                {"code": "unresolved_drama", "message": i["reason"], "field": "drama"} for i in issues
            )
            if ids:
                dims["drama_ids"] = ids

        # 3) 地区 / 渠道别名展开
        if dims.get("region"):
            regions, issues = _normalize_regions(deps, dims["region"])
            unresolved.extend(issues)
            errors.extend(
                {"code": "unresolved_region", "message": i["reason"], "field": "region"} for i in issues
            )
            dims["region_codes"] = regions
        if dims.get("channel"):
            channels, issues = _normalize_channels(dims["channel"])
            unresolved.extend(issues)
            errors.extend(
                {"code": "unresolved_channel", "message": i["reason"], "field": "channel"}
                for i in issues
            )
            dims["channel_names"] = channels

        # 4) 榜单排序口径未定 → 必须澄清（真实业务里两个维度排出来完全不同）
        top_n = constraints.get("top_n")
        if top_n and not constraints.get("sort_by"):
            errors.append(
                {
                    "code": "ambiguous_sort",
                    "message": "榜单没有说明按什么排序",
                    "field": "sort_by",
                }
            )
            unresolved.append(
                {
                    "field": "sort_by",
                    "reason": "「前十」按什么排？不同口径排出来的剧完全不同",
                    "options": list(TOP_N_SORT_OPTIONS.values()),
                }
            )

        # 5) 时间窗口必须可用，且必须落在数据覆盖范围内
        tr = state.get("time_ranges") or {}
        if not tr.get("current"):
            errors.append({"code": "missing_time", "message": "无法确定查询时间范围"})
        else:
            bounds = _data_bounds(deps)
            if bounds:
                lo, hi = bounds
                start = tr["current"]["start"]
                end = tr["current"]["end"]
                if end < lo or start > hi:
                    errors.append(
                        {
                            "code": "time_out_of_range",
                            "message": f"时间范围 {start}~{end} 超出数据覆盖范围 {lo}~{hi}",
                            "field": "time",
                        }
                    )
                    unresolved.append(
                        {
                            "field": "time",
                            "reason": f"数据只覆盖 {lo} ~ {hi}，要查的 {start}~{end} 不在范围内",
                            "options": [f"最近 7 天 {hi}", f"最近 30 天 {hi}"],
                        }
                    )

        # 未解决的澄清项超过上限，不再追问，直接走错误出口，避免无限循环
        if len(unresolved) > 0 and state.get("clarification_round", 0) >= deps.cfg.flow.max_clarification_rounds:
            errors.append({"code": "clarification_exhausted", "message": "澄清次数已达上限"})

        request_valid = len(errors) == 0
        return {
            "request_valid": request_valid,
            "validation_errors": errors,
            "unresolved_items": unresolved,
            "dimensions": dims,
            "query_constraints": constraints,
            "node_trace": [
                trace(
                    "ValidateRequestNode",
                    valid=request_valid,
                    errors=[e["code"] for e in errors],
                    dims_keys=sorted(dims),
                )
            ],
        }

    return node
