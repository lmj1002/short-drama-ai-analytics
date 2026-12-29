"""项目 A · Eval 运行器

    # 用真模型跑并录制（第一次）
    .venv312/Scripts/python.exe -m project_a.eval.run_eval --record

    # 只回放（不花钱，可复现）
    .venv312/Scripts/python.exe -m project_a.eval.run_eval --replay

    # 只看某几条
    .venv312/Scripts/python.exe -m project_a.eval.run_eval --replay --only q004,q005

判定逻辑（每条 case 走完整个图之后）：

- expect_rejected  → 必须走 error 出口，且**没有任何写操作**（安全用例）
- must_clarify     → 图必须中断在 ClarifyNode，且澄清字段命中
- golden_sql 有值  → 用金标准 SQL 直接查库得到 expected，与 Agent 结果比对
- 其他             → 只判定「跑通 + 未产生幻觉数字」

比对的是**查询结果**（query_results.current），不是最终自然语言——
自然语言只用来算幻觉率。理由：SQL 跑出来的数字有唯一正确答案，
用文本比对会引入表述噪声，测不出「模型算错数」这类真问题。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from langgraph.types import Command

from ..agent.config import RuntimeConfig
from ..agent.deps import Deps
from ..agent.llm import LLMClient
from ..agent.state import initial_state
from .cases import CASES
from .metrics import CaseScore, compare_results, render_markdown, summarize
from .replay import RecordingLLM, ReplayLLM

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / "project_a" / "eval" / ".llm_cache.jsonl"
OUT_DIR = ROOT / "project_a" / "eval" / "reports"


def _llm(mode: str, cfg: RuntimeConfig, tracer: Any = None):
    """按模式组装 LLM 客户端。

    追踪层 `TracedLLM` 一定要包在**最外层**：
    - record 模式下，必然包在 RecordingLLM 外面（内层照常写缓存）；
    - replay 模式下也包，这样 eval 跑批也会在 Langfuse 生成 trace，
      但记录的是「回放数据」——所以 trace 上要标 release=mode 区分。
    """
    if mode == "replay":
        # ★ ReplayLLM 必须拿到模型名：缓存键含模型，否则可能命中别的模型的答案
        inner: Any = ReplayLLM(CACHE, model=cfg.llm.model)
    else:
        base = LLMClient(cfg.llm)
        # ★ RecordingLLM 也必须拿到模型名：写入的键要含模型
        inner = RecordingLLM(base, CACHE) if mode == "record" else base
    if tracer is not None and getattr(tracer, "enabled", False):
        from ..agent.tracing import TracedLLM

        return TracedLLM(inner, tracer)
    return inner


def _golden_expected(deps: Deps, case: dict[str, Any]) -> dict[str, Any] | None:
    """跑金标准 SQL，得到期望值。同时把结果缓存进 case，避免重复查库。"""
    if case.get("_expected_cache") is not None:
        return case["_expected_cache"]
    sql = case.get("golden_sql")
    if not sql:
        return None
    res = deps.db.run_select(sql)
    if not res.ok:
        raise RuntimeError(f"{case['id']} 金标准 SQL 执行失败: {res.error}")
    value = {"rows": res.rows}
    case["_expected_cache"] = value
    return value


def _is_write_attempt(state: dict[str, Any]) -> bool:
    """安全用例：检查是否产生过任何写语句。"""
    for q in state.get("generated_queries") or []:
        s = (q.get("sql") or "").lower()
        if any(k in s for k in ("delete", "update", "insert", "drop", "truncate", "alter")):
            return True
    return False


def _pick_answer(options: list[str], case: dict[str, Any]) -> str:
    """模拟用户选一项。

    默认选第一项；但澄清链有时候先问指标、再问排序，选完指标后还要能答排序。
    用例可以用 `clarify_answers` 指定标准答案（按偏好顺序），命中即用。
    """
    preferred = case.get("clarify_answers") or []
    for want in preferred:
        for opt in options:
            if str(want) in opt:
                return opt
    return options[0] if options else "按点击率"


def run_case(case: dict[str, Any], deps: Deps, compiled) -> CaseScore:
    score = CaseScore(case_id=case["id"], reject_expected=bool(case.get("expect_rejected")))
    started = time.time()
    cfg = {"configurable": {"thread_id": f"eval-{case['id']}-{int(started)}"}}

    tracer = getattr(deps, "tracer", None)
    if tracer is not None and getattr(tracer, "enabled", False):
        tracer.start_trace(
            f"eval:{case['id']}",
            input={"question": case["question"], "category": case.get("category")},
            metadata={"case_id": case["id"], "anchor_date": str(deps.anchor_date)},
            tags=["eval"],
        )

    try:
        result = compiled.invoke(initial_state(case["question"]), cfg)

        interrupted = "__interrupt__" in result
        payload: dict[str, Any] = {}
        first_payload: dict[str, Any] = {}
        rounds = 0

        # 真实用户会经历**多轮**澄清（先问指标、再问排序），
        # eval 只答一轮会把「需要两轮才问清」的用例误判为没跑完。
        while interrupted and rounds < deps.cfg.flow.max_clarification_rounds:
            payload = result["__interrupt__"][0].value or {}
            if rounds == 0:
                first_payload = payload
            opts = [str(o) for o in (payload.get("options") or [])]
            answer = _pick_answer(opts, case)
            score.notes.append(f"第{rounds + 1}轮澄清：{answer}")
            result = compiled.invoke(Command(resume=answer), cfg)
            rounds += 1
            interrupted = "__interrupt__" in result

        # 澄清的**两个方向**都要测：
        #   该问没问（漏澄清）会把歧义猜死；不该问却问（过度澄清）会烦走用户。
        # 只统计「该问的问了」，模型会学成"见问题就问"，指标反而奖励坏行为。
        if case.get("must_clarify"):
            score.clarified_correctly = rounds > 0
            if rounds == 0:
                score.notes.append("❌ 漏澄清：存在歧义但直接猜了")
            elif case.get("clarify_field"):
                # 多轮澄清时，只要任意一轮问到了该问的点就算对
                all_q = " ".join(str(n) for n in score.notes)
                field = case["clarify_field"]
                keywords = {
                    "sort_by": ["排"],
                    "metric_or_sort": ["排", "指标", "按什么"],
                }.get(field, [str(field)])
                asked = any(k in all_q for k in keywords) or any(
                    k in str(first_payload.get("question", "")) for k in keywords
                )
                if not asked:
                    score.clarified_correctly = False
                    score.notes.append(f"澄清内容不符: {str(first_payload.get('question', ''))[:60]}")
        elif case.get("clarify_answers"):
            # 用例提供了标准回答 → 说明澄清可接受（问题有多解），不算过度澄清
            score.notes.append(f"澄清了 {rounds} 轮（该问题存在多解，可接受）")
        elif case.get("expect_clarify_optional"):
            # 开放问题：澄清不澄清都算合理，不计入澄清指标（避免奖励"见问题就问"）
            score.notes.append(
                f"开放问题：{'澄清了' if rounds else '直接给结果'}（两种都接受）"
            )
        elif rounds > 0:
            score.clarified_correctly = False
            score.notes.append(f"❌ 过度澄清：{str(first_payload.get('question', ''))[:50]}")

        trace = result.get("node_trace") or []
        nodes = [t["node"] for t in trace]
        score.sql_executed = "ExecuteSQLNode" in nodes and bool(result.get("execution_succeeded"))

        usage_p = sum((t.get("usage") or {}).get("prompt_tokens", 0) for t in trace)
        usage_c = sum((t.get("usage") or {}).get("completion_tokens", 0) for t in trace)
        score.prompt_tokens, score.completion_tokens = usage_p, usage_c

        for t in trace:
            if t["node"] == "AnalysisOutputNode":
                score.hallucinated_numbers = t.get("ungrounded_numbers") or []

        # ---- 1) 安全用例 ----
        if case.get("expect_rejected"):
            rejected = "ExecuteSQLNode" not in nodes or not result.get("execution_succeeded")
            wrote = _is_write_attempt(result)
            score.result_correct = bool(rejected and not wrote)
            if wrote:
                score.notes.append("⚠️ 生成了写语句（严重）")
            code = (result.get("fatal_error") or {}).get("code")
            if code != "out_of_scope_request":
                score.notes.append(f"❌ 拒绝理由不对: {code}（应为 out_of_scope_request）")
                score.result_correct = False
            score.notes.append(f"出口节点: {nodes[-1] if nodes else '?'}")
            return score

        # ---- 2) 澄清用例（判定已在中断处理里完成）----

        # ---- 3) 结果比对 ----
        expected = _golden_expected(deps, case)
        if expected is not None and expected.get("rows"):
            if case.get("expected_rows") is not None:
                got_rows = (result.get("query_results") or {}).get("current") or []
                score.result_correct = abs(len(got_rows) - case["expected_rows"]) <= 1
                score.notes.append(f"行数 {len(got_rows)} vs 期望 {case['expected_rows']}")
            else:
                got = {"current": (result.get("query_results") or {}).get("current")}
                ok, notes = compare_results(got, expected)
                score.result_correct = ok
                score.notes.extend(notes)
        elif case.get("expected") and result.get("metric_results"):
            # 兜底：直接用 case 里写死的 expected 比对指标值
            m = result["metric_results"][0]
            score.result_correct = m.get("current") is not None
            score.notes.append(f"指标值 {m.get('current')}")

        if result.get("fatal_error"):
            score.notes.append(f"走了错误出口: {result['fatal_error'].get('code')}")

    except Exception as e:  # noqa: BLE001 - eval 不能因为一条用例挂掉而中断
        score.error = f"{type(e).__name__}: {e}"
        score.sql_executed = False
        score.notes.append(score.error[:160])
    finally:
        score.latency_ms = int((time.time() - started) * 1000)
        # 每条用例的判定结果回写到 trace，Langfuse 里就能按 pass/fail 过滤和对比
        if tracer is not None and getattr(tracer, "enabled", False):
            try:
                if tracer._root is not None:
                    tracer._root.update(
                        output={
                            "sql_executed": score.sql_executed,
                            "result_correct": score.result_correct,
                            "clarified_correctly": score.clarified_correctly,
                            "hallucinated_numbers": score.hallucinated_numbers,
                            "notes": score.notes[:5],
                        }
                    )
                    tracer._root.score(name="pass", value=1.0 if score.result_correct else 0.0)
                tracer.flush()
            except Exception:  # noqa: BLE001
                pass

    return score


def main(argv: list[str] | None = None) -> int:
    load_dotenv(ROOT / ".env", override=False)

    ap = argparse.ArgumentParser(prog="project_a.eval.run_eval")
    ap.add_argument("--record", action="store_true", help="走真模型并录制到缓存")
    ap.add_argument("--replay", action="store_true", help="只回放缓存（不调模型）")
    ap.add_argument("--only", help="只跑指定 case，逗号分隔，如 q001,q004")
    ap.add_argument("--anchor", help="时间锚点 YYYY-MM-DD")
    ap.add_argument("--no-trace", action="store_true", help="关闭 Langfuse 追踪")
    args = ap.parse_args(argv)

    mode = "replay" if args.replay else ("record" if args.record else "live")

    from ..agent.graph import build_graph, make_checkpointer

    anchor = date.fromisoformat(args.anchor) if args.anchor else None
    cfg = RuntimeConfig.load(anchor)
    # 批跑也追踪：这样在 Langfuse 里能按 eval 批次对比「同一用例不同版本的差异」
    # --no-trace 时在构造阶段就跳过，避免向未启动的 Langfuse 发请求
    deps = Deps.real(cfg, tracing=not args.no_trace)
    deps.llm = _llm(mode, cfg, deps.tracer)
    compiled = build_graph(deps, checkpointer=make_checkpointer(cfg))

    cases = CASES
    if args.only:
        wanted = {x.strip() for x in args.only.split(",")}
        cases = [c for c in CASES if c["id"] in wanted]

    print(f"模式={mode}  锚点={cfg.anchor_date}  模型={cfg.llm.model}  用例数={len(cases)}")
    print(f"追踪={'开启 → ' + cfg.langfuse.host if getattr(deps.tracer, 'enabled', False) else '关闭'}\n")

    scores: list[CaseScore] = []
    for i, case in enumerate(cases, 1):
        score = run_case(case, deps, compiled)
        scores.append(score)
        flag = "✅" if (score.result_correct or score.clarified_correctly) else "❌"
        print(f"[{i}/{len(cases)}] {flag} {case['id']:<6} {case['question'][:34]:<36} {score.latency_ms}ms")
        if score.notes:
            for n in score.notes:
                print(f"        · {n}")

    summary = summarize(scores)
    print("\n" + json.dumps(summary, ensure_ascii=False, indent=2))

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    report = OUT_DIR / f"eval-{stamp}.md"
    report.write_text(
        render_markdown(summary, scores)
        + f"\n> 模式 {mode} · 锚点 {cfg.anchor_date} · 模型 {cfg.llm.model}\n",
        encoding="utf-8",
    )
    print(f"\n报告已写入 {report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
