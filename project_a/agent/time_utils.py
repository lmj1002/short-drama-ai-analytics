"""时间窗口解析 + 日期归一化

LLM 只负责把「这周」「昨天」「上个礼拜」翻译成结构化标记，**真正算日期的是这里的
确定性代码**。理由：日期算错会让整条链路静默返回空结果，是最难发现的错误类型。

支持 window 形态：
  {"type": "range", "start": "2026-09-11", "end": "2026-09-17"}
  {"type": "relative", "preset": "this_week" | "last_week" | "yesterday" | "last_7d" | ...}
  {"type": "none"}   ← 用户没说时间，交给 ValidateRequest 决定默认值
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

RELATIVE_DAYS = {
    # ★ "today"/"yesterday" 是**单日**，不是「区间」——早期实现把 yesterday
    # 返回成 (anchor-1, anchor) 两天，导致「昨天 ROI」把今天的数据也算进去了。
    "today": 0,
    "yesterday": 1,
    # last_Nd = 含当天的滚动 N 天，例如 last_3d = 前天到今天（3 天）
    "last_2d": 2,
    "last_3d": 3,
    "last_7d": 7,
    "last_14d": 14,
    "last_30d": 30,
}

# 单日型预设：返回 (anchor-N, anchor-N)
SINGLE_DAY_PRESETS = {"today": 0, "yesterday": 1}

# 区间型预设：返回 (anchor-(N-1), anchor)，共 N 天
RANGE_PRESETS = {"last_2d": 2, "last_3d": 3, "last_7d": 7, "last_14d": 14, "last_30d": 30}

WEEK_PRESETS = {
    "this_week": 0,
    "last_week": -7,
}


def _week_bounds(anchor: date, week_offset: int = 0) -> tuple[date, date]:
    """滚动 7 天窗口。运营口径是「最近 7 天」而不是自然周，这里统一按滚动算。

    若业务要求自然周（周一到周日），只改这一个函数即可，eval 基线同步重算。
    """
    end = anchor + timedelta(days=week_offset)
    return end - timedelta(days=6), end


def resolve_window(window: dict[str, Any] | None, anchor: date) -> tuple[date, date, str] | None:
    """返回 (start, end, label)；无法解析返回 None。"""
    if not window:
        return None

    wtype = window.get("type")

    if wtype == "range":
        try:
            start = date.fromisoformat(str(window["start"]))
            end = date.fromisoformat(str(window["end"]))
        except (KeyError, ValueError):
            return None
        if end < start:
            start, end = end, start
        return start, end, f"{start}~{end}"

    if wtype == "relative":
        preset = window.get("preset")
        if preset in WEEK_PRESETS:
            start, end = _week_bounds(anchor, WEEK_PRESETS[preset])
            return start, end, preset
        if preset in SINGLE_DAY_PRESETS:
            day = anchor - timedelta(days=SINGLE_DAY_PRESETS[preset])
            return day, day, preset
        if preset in RANGE_PRESETS:
            n = RANGE_PRESETS[preset]
            return anchor - timedelta(days=n - 1), anchor, preset

    if wtype == "month":
        start = anchor - timedelta(days=29)
        return start, anchor, "last_30d"

    return None


def previous_window(start: date, end: date) -> tuple[date, date]:
    """紧邻的上一个等长窗口，用于环比。"""
    span = (end - start).days + 1
    return start - timedelta(days=span), start - timedelta(days=1)


def build_time_ranges(
    current_window: dict[str, Any] | None,
    compare: bool,
    anchor: date,
    default_days: int = 7,
) -> dict[str, Any]:
    """产出 State.time_ranges。

    结构：
      {
        "current": {"start", "end", "label"},
        "previous": {"start", "end"} | None,
        "compare": bool,
        "anchor": "2026-09-17",
        "assumed": bool        # 用户没说时间而被填默认值
      }
    """
    assumed = False
    resolved = resolve_window(current_window, anchor)
    if resolved is None:
        end = anchor
        start = anchor - timedelta(days=default_days - 1)
        label = f"默认近{default_days}天"
        assumed = current_window is None
    else:
        start, end, label = resolved

    ranges: dict[str, Any] = {
        "current": {"start": start.isoformat(), "end": end.isoformat(), "label": label},
        "compare": bool(compare),
        "anchor": anchor.isoformat(),
        "assumed": assumed,
    }

    if compare:
        prev_start, prev_end = previous_window(start, end)
        ranges["previous"] = {"start": prev_start.isoformat(), "end": prev_end.isoformat()}

    return ranges


def sql_date_bounds(time_ranges: dict[str, Any], which: str = "current") -> tuple[str, str]:
    rng = time_ranges[which]
    return rng["start"], rng["end"]
