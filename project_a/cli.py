"""项目 A · 命令行入口

用法（在 `short-drama-ai-analytics/` 目录下）：

    # 单次提问
    .venv312/Scripts/python.exe -m project_a.cli "这周 ROI 怎么样？"

    # 指定时间锚点（mock 数据默认锚到 2026-09-17）
    .venv312/Scripts/python.exe -m project_a.cli --anchor 2026-09-17 "昨天充值多少"

    # 导出图结构
    .venv312/Scripts/python.exe -m project_a.cli --mermaid

    # 只看最后的 JSON
    .venv312/Scripts/python.exe -m project_a.cli --json "中东这周充值多少"

澄清交互：图在 ClarifyNode 处中断时，CLI 会把问题与选项打印出来，
读取你的输入后用 `Command(resume=...)` 恢复，不需要重启进程。
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import date
from pathlib import Path
from typing import Any

from langgraph.types import Command

from .agent.config import RuntimeConfig
from .agent.deps import Deps
from .agent.graph import build_graph, make_checkpointer
from .agent.state import initial_state


ROOT = Path(__file__).resolve().parents[1]


def _load_env() -> None:
    """读项目根的 .env（不覆盖已存在的环境变量）。"""
    try:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env", override=False)
    except Exception:  # noqa: BLE001 - 没有 .env 时用系统环境变量
        pass


def _print_interrupt(payload: dict[str, Any]) -> str:
    print("\n" + "─" * 60)
    print("❓ 需要澄清：" + str(payload.get("question", "")))
    options = payload.get("options") or []
    for i, opt in enumerate(options, 1):
        print(f"   {i}. {opt}")
    print("─" * 60)
    raw = input("你的回答：").strip()
    if raw.isdigit() and 1 <= int(raw) <= len(options):
        return str(options[int(raw) - 1])
    return raw


def _summarize(values: dict[str, Any]) -> None:
    print("\n=== 回答 ===")
    print(values.get("final_answer") or "（无）")

    metrics = values.get("metric_results") or []
    if metrics:
        print("\n=== 指标 ===")
        reason_text = {
            "tabular_result": "（表格结果，见下方明细）",
            "missing_operand": "（缺少数值，无法计算）",
            "zero_denominator": "（分母为 0，ROI 无定义）",
            "no_data": "（该时间范围无数据）",
        }
        for m in metrics:
            cur = m.get("current")
            if cur is not None:
                text = f"{cur:,.4g}"
                delta = m.get("delta") or {}
                if delta.get("pct") is not None:
                    text += f"（环比 {delta['pct']:+.1%}）"
            else:
                text = reason_text.get(str(m.get("reason")), "无数据")
            print(f"- {m.get('metric_name')}({m.get('metric_key')}): {text}")

            # 表格类结果（分渠道 / 榜单）在这里展开，否则用户只看到「无数据」
            details = m.get("details")
            if isinstance(details, list) and details:
                headers = list(details[0].keys())
                print("  " + " | ".join(headers))
                for row in details[:10]:
                    print("  " + " | ".join(str(row.get(h)) for h in headers))
                if len(details) > 10:
                    print(f"  … 共 {len(details)} 行")

    warnings = values.get("data_quality_warnings") or []
    if warnings:
        print("\n=== 数据质量提示 ===")
        for w in warnings[:5]:
            print(f"- [{w.get('code')}] {w.get('message')}")

    trace = values.get("node_trace") or []
    if trace:
        print("\n=== 执行轨迹 ===")
        for t in trace:
            print(f"- {t.get('node')}")

    ungrounded = [
        t.get("ungrounded_numbers")
        for t in trace
        if t.get("node") == "AnalysisOutputNode" and t.get("ungrounded_numbers")
    ]
    if ungrounded:
        print(f"\n⚠️ 答案中存在无法溯源的数字：{ungrounded}")


def run_query(question: str, cfg: RuntimeConfig, as_json: bool) -> int:
    deps = Deps.real(cfg)
    checkpointer = make_checkpointer(cfg)
    graph = build_graph(deps, checkpointer=checkpointer)
    thread_id = f"cli-{uuid.uuid4().hex[:8]}"
    config = {"configurable": {"thread_id": thread_id}}

    tracer = getattr(deps, "tracer", None)
    if tracer is not None and getattr(tracer, "enabled", False):
        tracer.start_trace(
            "data-agent-query",
            user_id="local-dev",
            session_id=thread_id,
            input={"question": question},
            metadata={"anchor_date": str(cfg.anchor_date), "model": cfg.llm.model},
        )

    state = initial_state(question)
    result = graph.invoke(state, config)

    # 处理中断：最多 2 轮，与 MAX_CLARIFICATION_ROUNDS 对应
    rounds = 0
    while "__interrupt__" in result and rounds < cfg.flow.max_clarification_rounds:
        interrupts = result["__interrupt__"]
        payload = interrupts[0].value if hasattr(interrupts[0], "value") else {}
        answer = _print_interrupt(payload)
        result = graph.invoke(Command(resume=answer), config)
        rounds += 1

    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        _summarize(result)

    if tracer is not None and getattr(tracer, "enabled", False):
        try:
            if tracer._root is not None:
                tracer._root.update(
                    output={
                        "final_answer": (result.get("final_answer") or "")[:2000],
                        "fatal_error": result.get("fatal_error"),
                        "clarification_round": result.get("clarification_round", 0),
                        "sql_retry_count": result.get("sql_retry_count", 0),
                    }
                )
            url = tracer.trace_url()
            if url:
                print(f"\n🔗 trace: {url}")
        except Exception:  # noqa: BLE001
            pass
        tracer.flush()

    if result.get("fatal_error"):
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    # ★ 必须在 RuntimeConfig.load() 之前读 .env —— 配置对象在构造时就固化了环境变量，
    #   晚一步读等于没读（这会静默关掉追踪，且不报错）。
    _load_env()

    parser = argparse.ArgumentParser(prog="project_a.cli", description="海外短剧运营数据 Agent")
    parser.add_argument("question", nargs="?", help="自然语言问题")
    parser.add_argument("--anchor", help="时间锚点 YYYY-MM-DD（默认读库内最新日期）")
    parser.add_argument("--json", action="store_true", help="输出完整 state JSON")
    parser.add_argument("--mermaid", action="store_true", help="打印图结构后退出")
    args = parser.parse_args(argv)

    if args.mermaid:
        from .agent.graph import graph_mermaid

        print(graph_mermaid())
        return 0

    if not args.question:
        parser.print_help()
        return 2

    anchor = date.fromisoformat(args.anchor) if args.anchor else None
    cfg = RuntimeConfig.load(anchor)
    return run_query(args.question, cfg, args.json)


if __name__ == "__main__":
    sys.exit(main())
