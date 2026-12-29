"""项目 A · HTTP 服务运行时

封装三件事，让 HTTP 层只做协议转换：

1. **会话续跑** —— 图实例 + checkpointer + 按 thread_id 的互斥锁，
   保证同一 thread 不会被两个请求同时推进。
2. **每请求独立依赖** —— `Deps` 里的 tracer 带可变的 `_root` / `_span_stack`，
   跨请求共享会把 trace 串在一起；LLM / DB 客户端本身无状态，重建很便宜。
   Langfuse 客户端（含后台线程）全局只建一个，每个请求只新建一层 `LangfuseTracer`。
3. **用量统计** —— 在 LLM 外层套一个计数器，把整次运行（可能多次 LLM 调用）
   的 token 累加起来，供 Gateway 审计日志使用。
"""

from __future__ import annotations

import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Callable, Iterator

from langgraph.types import Command

from ..agent.config import RuntimeConfig
from ..agent.db import fetch_one
from ..agent.deps import Deps, RealDB
from ..agent.graph import build_graph, make_checkpointer
from ..agent.llm import LLMClient
from ..agent.state import initial_state
from ..agent.tracing import LangfuseTracer, NullTracer, TracedLLM
from . import metrics as svc_metrics
from .mock_llm import MockConfig

# 同时推进的查询数上限。每个查询是阻塞的（LLM / MySQL IO），
# 不限流会让线程池被长查询占满，连 /health 都回不来。
MAX_CONCURRENT_RUNS = 4
# 排队等待并发槽位的上限。超过说明服务已经在拖垮，宁可快速失败。
QUEUE_TIMEOUT_S = 120
# 流式模式下多久没有事件就发一次心跳注释行。
# 一次 GenerateSQL 的 LLM 调用可达 90s，中间不发心跳会被代理判定空闲而断连。
HEARTBEAT_S = 15.0

# stream_mode="updates" 给出的 key 是图里的节点名（snake_case）；
# 对外统一用类名，与 node_trace 里的 `node` 字段一致，前端不用做映射。
NODE_LABELS = {
    "parse_intent": "ParseIntentNode",
    "validate_request": "ValidateRequestNode",
    "clarify": "ClarifyNode",
    "generate_sql": "GenerateSQLNode",
    "validate_sql": "ValidateSQLNode",
    "repair_sql": "RepairSQLNode",
    "execute_sql": "ExecuteSQLNode",
    "calc": "CalcNode",
    "analysis_output": "AnalysisOutputNode",
    "error_output": "ErrorOutputNode",
}
# 这些节点的"完成"才是用户真正在意的阶段变化；其余照常发，但前端可选择性展示。
PHASE_HINTS = {
    "ParseIntentNode": "理解问题",
    "ValidateRequestNode": "校验请求",
    "GenerateSQLNode": "生成查询",
    "ValidateSQLNode": "校验查询",
    "RepairSQLNode": "修正查询",
    "ExecuteSQLNode": "执行查询",
    "CalcNode": "计算指标",
    "AnalysisOutputNode": "撰写结论",
}


class ThreadNotFound(Exception):
    """thread_id 不存在（从未提交过，或 checkpointer 被清空）。"""


class NotAwaitingClarification(Exception):
    """thread 已结束，或当前没有待回答的澄清。"""


class ServiceBusy(Exception):
    """并发槽位已满。"""


# 工作线程往队列里放这个就代表「没有更多事件了」。
_DONE = object()


@dataclass
class StreamHandle:
    """一条进行中的流。

    `events` 里是 `(event_name, payload)` 二元组；工作线程结束时放入 `_DONE`。
    心跳由消费方按超时生成 —— 工作线程在阻塞的 LLM 调用里没法发心跳，
    但它的阻塞恰好就是「没有事件」的情况，所以交给消费方计时更可靠。
    """

    thread_id: str
    events: queue.Queue
    stop: threading.Event
    usage: dict[str, int] = field(default_factory=lambda: {"llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})


class UsageCountingLLM:
    """LLMLike 适配器：透传调用，累计 token。

    `chat_json` 内部可能重试，重试发生在内层客户端里，所以外层的
    `llm_calls` 记的是「节点发起的调用次数」，不是 HTTP 请求次数 ——
    审计关心的是前者。token 取最后一次 `last_usage`（内层每次调用都会覆盖），
    这里累计而不是相加，因为内层重试只保留最终值。
    """

    def __init__(self, inner: Any):
        self.inner = inner
        self.last_usage: dict[str, Any] = {}
        self.llm_calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0

    def _absorb(self) -> None:
        usage = getattr(self.inner, "last_usage", None) or {}
        self.last_usage = dict(usage)
        self.llm_calls += 1
        self.prompt_tokens += int(usage.get("prompt_tokens") or 0)
        self.completion_tokens += int(usage.get("completion_tokens") or 0)

    def chat(self, system: str, user: str, **kwargs: Any) -> str:
        try:
            return self.inner.chat(system, user, **kwargs)
        finally:
            self._absorb()

    def chat_json(self, system: str, user: str, **kwargs: Any) -> dict[str, Any]:
        try:
            return self.inner.chat_json(system, user, **kwargs)
        finally:
            self._absorb()

    def usage(self) -> dict[str, int]:
        return {
            "llm_calls": self.llm_calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.prompt_tokens + self.completion_tokens,
        }


def _clean(value: Any) -> Any:
    """把 Agent 输出转成 JSON 友好的结构。

    pymysql 的 SUM 返回 Decimal，时间字段可能是 date —— 直接把 state 丢给
    FastAPI 会 500。这里显式转换：Decimal → float（指标是可展示的数值，
    不需要精确尾数），date → ISO 字符串，其余未知类型退化为 str。
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_clean(v) for v in value]
    return str(value)


@dataclass
class QueryOutcome:
    """一次 /query 或 /resume 的结果，已裁剪为对外可见字段。"""

    thread_id: str
    status: str  # completed | need_clarification | failed
    elapsed_ms: int
    final_answer: str | None = None
    clarification: dict[str, Any] | None = None
    metrics: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    clarification_round: int = 0
    sql_retry_count: int = 0
    error_code: str | None = None
    trace_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _clean(
            {
                "thread_id": self.thread_id,
                "status": self.status,
                "final_answer": self.final_answer,
                "clarification": self.clarification,
                "metrics": self.metrics,
                "warnings": self.warnings,
                "clarification_round": self.clarification_round,
                "sql_retry_count": self.sql_retry_count,
                "error_code": self.error_code,
                "trace_url": self.trace_url,
            }
        )


class AgentRuntime:
    """服务进程内的单例：配置、checkpointer、tracer 工厂、会话锁。"""

    def __init__(self, cfg: RuntimeConfig | None = None):
        self.cfg = cfg or RuntimeConfig.load()
        self.checkpointer = make_checkpointer(self.cfg)
        self._tracer_factory = self._build_tracer_factory()
        self._runs = threading.BoundedSemaphore(MAX_CONCURRENT_RUNS)
        self._thread_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        # 负载测试 / 故障注入：LLM_MOCK=1 时用录制缓存回放代替真实模型（默认 None）。
        self._mock = MockConfig.from_env(self.cfg.llm)

    # ------------------------------------------------------------------
    # 追踪：客户端全局一个，tracer 每请求一个
    # ------------------------------------------------------------------
    def _build_tracer_factory(self):
        """复刻 `agent.tracing.build_tracer` 的降级逻辑，但只探活一次。

        直接每请求调 `build_tracer()` 会每请求新建一个 Langfuse 客户端
        （自带后台线程与 flush 队列），既慢又漏资源。
        """
        lf = self.cfg.langfuse
        if not (lf.public_key and lf.secret_key):
            return NullTracer
        try:
            from langfuse import Langfuse

            client = Langfuse(
                public_key=lf.public_key,
                secret_key=lf.secret_key,
                host=lf.host,
                flush_at=lf.flush_at,
                release=lf.release,
                enabled=True,
            )
            if not client.auth_check():
                return NullTracer
            host = lf.host
            return lambda: LangfuseTracer(client, host)
        except Exception:  # noqa: BLE001 - 追踪不可用不阻断服务
            return NullTracer

    def _thread_lock(self, thread_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._thread_locks.setdefault(thread_id, threading.Lock())

    # ------------------------------------------------------------------
    # 图执行
    # ------------------------------------------------------------------
    def _run(
        self,
        thread_id: str,
        *,
        question: str | None,
        resume: str | None,
        user_id: str | None,
        trace: dict[str, str] | None = None,
    ) -> tuple[QueryOutcome, dict[str, int]]:
        started = time.perf_counter()
        svc_metrics.gauge_add("agent_active_runs", 1)
        run_status = "error"
        try:
            tracer, llm, graph, config = self._new_run_context(
                thread_id, question=question, resume=resume, user_id=user_id, trace=trace
            )

            try:
                if question is not None:
                    result = graph.invoke(initial_state(question), config)
                else:
                    result = graph.invoke(Command(resume=resume), config)
            finally:
                if getattr(tracer, "enabled", False):
                    tracer.flush()

            snapshot = graph.get_state(config)
            values = snapshot.values or result
            outcome = self._summarize(
                thread_id=thread_id,
                values=values,
                interrupts=snapshot.interrupts,
                elapsed_ms=int((time.perf_counter() - started) * 1000),
            )
            outcome.trace_url = self._finish_trace(tracer, llm, outcome)
            usage = llm.usage()
            run_status = outcome.status
            svc_metrics.inc("agent_llm_calls_total", usage.get("llm_calls", 0))
            svc_metrics.inc("agent_llm_tokens_total", usage.get("total_tokens", 0), {"kind": "total"})
            return outcome, usage
        finally:
            svc_metrics.inc("agent_runs_total", labels={"status": run_status})
            svc_metrics.observe("agent_run_duration_seconds", time.perf_counter() - started)
            svc_metrics.gauge_add("agent_active_runs", -1)

    def _summarize(
        self,
        *,
        thread_id: str,
        values: dict[str, Any],
        interrupts: tuple[Any, ...] | list[Any],
        elapsed_ms: int,
    ) -> QueryOutcome:
        if interrupts:
            payload = interrupts[0].value if hasattr(interrupts[0], "value") else {}
            payload = payload or {}
            return QueryOutcome(
                thread_id=thread_id,
                status="need_clarification",
                elapsed_ms=elapsed_ms,
                clarification={
                    "question": payload.get("question", ""),
                    "options": list(payload.get("options") or []),
                    "round": payload.get("round", 1),
                },
                clarification_round=int(values.get("clarification_round") or 0),
                sql_retry_count=int(values.get("sql_retry_count") or 0),
            )

        fatal = values.get("fatal_error") if isinstance(values, dict) else None
        return QueryOutcome(
            thread_id=thread_id,
            status="failed" if fatal else "completed",
            elapsed_ms=elapsed_ms,
            final_answer=values.get("final_answer"),
            metrics=list(values.get("metric_results") or []),
            warnings=list(values.get("data_quality_warnings") or []),
            clarification_round=int(values.get("clarification_round") or 0),
            sql_retry_count=int(values.get("sql_retry_count") or 0),
            error_code=(fatal or {}).get("code") if fatal else None,
        )

    # ------------------------------------------------------------------
    # 对外入口
    # ------------------------------------------------------------------
    def _acquire_slot(self, path: str) -> None:
        """JSON 路径：等槽位（最多 QUEUE_TIMEOUT_S），并记录排队时长 / 拒绝次数。"""
        waited_from = time.perf_counter()
        if not self._runs.acquire(timeout=QUEUE_TIMEOUT_S):
            svc_metrics.inc("agent_slot_rejected_total", labels={"path": path})
            raise ServiceBusy("服务繁忙，请稍后重试")
        svc_metrics.observe("agent_queue_wait_seconds", time.perf_counter() - waited_from)

    def submit(
        self, question: str, user_id: str | None = None, trace: dict[str, str] | None = None
    ) -> tuple[QueryOutcome, dict[str, int]]:
        self._acquire_slot("json")
        try:
            thread_id = f"http-{uuid.uuid4().hex}"
            return self._run(thread_id, question=question, resume=None, user_id=user_id, trace=trace)
        finally:
            self._runs.release()

    def resume(
        self, thread_id: str, answer: str, user_id: str | None = None, trace: dict[str, str] | None = None
    ) -> tuple[QueryOutcome, dict[str, int]]:
        self._acquire_slot("json")
        try:
            with self._thread_lock(thread_id):
                # 先确认存在且停在中断点 —— 对已结束的 thread 调 invoke(resume)
                # 不会报错（会静默返回旧结果），必须在这里拦。
                self._require_awaiting(thread_id)
                return self._run(thread_id, question=None, resume=answer, user_id=user_id, trace=trace)
        finally:
            self._runs.release()

    def _require_awaiting(self, thread_id: str) -> None:
        probe = self._probe_graph().get_state({"configurable": {"thread_id": thread_id}})
        if probe.created_at is None:
            raise ThreadNotFound(thread_id)
        if not probe.interrupts:
            raise NotAwaitingClarification(thread_id)

    # ------------------------------------------------------------------
    # 对账：读取某个 thread 的最后快照
    # ------------------------------------------------------------------
    def snapshot(self, thread_id: str) -> QueryOutcome:
        """返回 thread 的最终状态，供 SSE 断线后对账。

        不推进图，只读 checkpoint。四种情况：
        - thread 不存在 → ThreadNotFound
        - 仍在等澄清    → status=need_clarification + clarification
        - 图还在跑      → status=in_progress（next 非空、无 interrupt）
        - 已结束        → completed / failed + 结果

        ★ 最后两种必须分开：只靠「有没有 fatal_error」会把**跑到一半**的
        checkpoint 误判成 completed（还带着空答案），客户端会以为拿到了结果。
        """
        snap = self._probe_graph().get_state({"configurable": {"thread_id": thread_id}})
        if snap.created_at is None:
            raise ThreadNotFound(thread_id)
        outcome = self._summarize(
            thread_id=thread_id,
            values=snap.values or {},
            interrupts=snap.interrupts,
            elapsed_ms=0,
        )
        if outcome.status == "completed" and snap.next:
            # 还有待执行的节点 → 图没跑完（正在跑，或断线时提前停了）。
            outcome.status = "in_progress"
            outcome.final_answer = None
            outcome.metrics = []
        return outcome

    def _probe_graph(self):
        """只用于读快照的图实例（不会执行节点）。

        ★ 必须用**真实图**：LangGraph 读 checkpoint 时会按图的节点集合过滤
        pending tasks，拿一张假图（比如只有一个 noop 节点的空图）去 get_state，
        `next` 与 `interrupts` 永远是空的 —— 看起像「会话已结束」，
        实际只是快照里的 `clarify` 节点不在那张图里。
        """
        if getattr(self, "_probe_graph_cache", None) is None:
            probe_deps = Deps(
                cfg=self.cfg, llm=LLMClient(self.cfg.llm), db=RealDB(self.cfg), tracer=self._tracer_factory()
            )
            self._probe_graph_cache = build_graph(probe_deps, checkpointer=self.checkpointer)
        return self._probe_graph_cache

    # ------------------------------------------------------------------
    # 流式执行
    # ------------------------------------------------------------------
    def _new_run_context(
        self,
        thread_id: str,
        *,
        question: str | None,
        resume: str | None,
        user_id: str | None,
        trace: dict[str, str] | None = None,
    ):
        """构造一次运行所需的一切：独立 Deps、图、trace、config。

        与 `_run` 共用同一套装配，避免两条路径慢慢走偏。
        """
        tracer = self._tracer_factory()
        inner_llm: Any = self._mock.new_llm() if self._mock is not None else LLMClient(self.cfg.llm)
        if getattr(tracer, "enabled", False):
            inner_llm = TracedLLM(inner_llm, tracer)
        llm = UsageCountingLLM(inner_llm)
        deps = Deps(cfg=self.cfg, llm=llm, db=RealDB(self.cfg), tracer=tracer)
        graph = build_graph(deps, checkpointer=self.checkpointer)
        config = {"configurable": {"thread_id": thread_id}}

        if getattr(tracer, "enabled", False):
            metadata = {"anchor_date": str(self.cfg.anchor_date), "model": self.cfg.llm.model}
            if trace:
                # 来自 Gateway 的关联 ID：traceparent (W3C) + gateway_trace_id (审计行 trace_id)。
                # 在 Langfuse 按 metadata.gateway_trace_id 搜索，即可对应到审计行。
                metadata.update({k: v for k, v in trace.items() if v})
            tracer.start_trace(
                "data-agent-resume" if resume is not None else "data-agent-query",
                user_id=user_id or "anonymous",
                session_id=thread_id,
                input={"question": question} if question is not None else {"resume": resume},
                metadata=metadata,
            )
        return tracer, llm, graph, config

    def _finish_trace(self, tracer: Any, llm: UsageCountingLLM, outcome: QueryOutcome) -> str | None:
        if getattr(tracer, "enabled", False):
            tracer.flush()
            if tracer._root is not None:
                try:
                    tracer._root.update(
                        output={
                            "status": outcome.status,
                            "final_answer": (outcome.final_answer or "")[:2000],
                            "error_code": outcome.error_code,
                            "usage": llm.usage(),
                        }
                    )
                except Exception:  # noqa: BLE001
                    pass
        return tracer.trace_url()

    def submit_stream(
        self, question: str, user_id: str | None = None, trace: dict[str, str] | None = None
    ) -> StreamHandle:
        """开始一次提问的流。返回后由消费方迭代事件；图在工作线程里跑。"""
        thread_id = f"http-{uuid.uuid4().hex}"
        return self._start_stream(
            thread_id,
            question=question,
            resume=None,
            user_id=user_id,
            precheck=None,
            trace=trace,
        )

    def resume_stream(
        self, thread_id: str, answer: str, user_id: str | None = None, trace: dict[str, str] | None = None
    ) -> StreamHandle:
        """续跑澄清。先同步校验 thread 状态，校验失败直接抛异常（走 JSON 错误响应，
        不会开流）—— 这样 404/409 仍是标准 HTTP 语义，而不是流里的一个事件。"""
        with self._thread_lock(thread_id):
            self._require_awaiting(thread_id)
        return self._start_stream(
            thread_id,
            question=None,
            resume=answer,
            user_id=user_id,
            precheck=lambda: self._require_awaiting(thread_id),
            trace=trace,
        )

    def _start_stream(
        self,
        thread_id: str,
        *,
        question: str | None,
        resume: str | None,
        user_id: str | None,
        precheck: Callable[[], None] | None,
        trace: dict[str, str] | None = None,
    ) -> StreamHandle:
        if not self._runs.acquire(blocking=False):
            # 流式接口不排队：占着 HTTP 连接排队，客户端体验和资源占用都不划算。
            svc_metrics.inc("agent_slot_rejected_total", labels={"path": "sse"})
            raise ServiceBusy("服务繁忙，请稍后重试")

        handle = StreamHandle(thread_id=thread_id, events=queue.Queue(), stop=threading.Event())

        def work() -> None:
            started = time.perf_counter()
            seq = 0
            run_status = "error"
            svc_metrics.gauge_add("agent_active_runs", 1)

            def emit(name: str, payload: dict[str, Any]) -> None:
                handle.events.put((name, payload))

            def progress(node_name: str) -> None:
                nonlocal seq
                seq += 1
                label = NODE_LABELS.get(node_name, node_name)
                emit(
                    "progress",
                    {
                        "seq": seq,
                        "node": label,
                        "phase": PHASE_HINTS.get(label, ""),
                        "elapsed_ms": int((time.perf_counter() - started) * 1000),
                    },
                )

            tracer = None
            llm = None
            try:
                if precheck is not None:
                    precheck()

                emit("meta", {"thread_id": thread_id, "status": "running"})

                tracer, llm, graph, config = self._new_run_context(
                    thread_id, question=question, resume=resume, user_id=user_id, trace=trace
                )
                handle.usage = llm.usage()  # 共享同一个 dict 对象，后续实时反映

                stream_input: Any = initial_state(question) if question is not None else Command(resume=resume)
                interrupted = False
                for chunk in graph.stream(stream_input, config, stream_mode="updates"):
                    # ★ 客户端断线时不 break：让图继续跑完，checkpoint 才落到
                    # 一致的终态，对账接口（GET /query/{tid}）才有「最终结果」可取。
                    # 断线后只是不再往外发事件，别浪费已经花出去的 LLM 调用。
                    if "__interrupt__" in chunk:
                        interrupted = True
                        break
                    if handle.stop.is_set():
                        continue  # 不发事件，但继续推进（不阻塞：chunk 已在手）
                    for node_name in chunk:
                        progress(node_name)

                snapshot = graph.get_state(config)
                outcome = self._summarize(
                    thread_id=thread_id,
                    values=snapshot.values or {},
                    interrupts=snapshot.interrupts,
                    elapsed_ms=int((time.perf_counter() - started) * 1000),
                )
                outcome.trace_url = self._finish_trace(tracer, llm, outcome)
                run_status = "need_clarification" if interrupted else outcome.status

                if handle.stop.is_set():
                    return  # 客户端已断开：不写终态帧，审计由 Gateway 侧按断线记
                if interrupted or outcome.status == "need_clarification":
                    emit("clarification", {
                        "thread_id": thread_id,
                        "question": (outcome.clarification or {}).get("question", ""),
                        "options": (outcome.clarification or {}).get("options", []),
                        "round": (outcome.clarification or {}).get("round", 1),
                        # 澄清这一轮也消耗了 token（ParseIntent 至少调了一次 LLM）。
                        # 带上它，Gateway 的审计才不会被记成 0。
                        "usage": llm.usage(),
                    })
                else:
                    final = outcome.to_dict()
                    # 保留 thread_id：前端导出与「对账」要用它；meta 也发过一份，
                    # 但客户端不应被要求记住一条中间帧。
                    final["usage"] = llm.usage()
                    emit("final", final)
            except Exception as e:  # noqa: BLE001 - 任何异常都要变成 error 帧，不能无声断流
                if tracer is not None and llm is not None:
                    try:
                        self._finish_trace(tracer, llm, QueryOutcome(thread_id=thread_id, status="failed", elapsed_ms=0))
                    except Exception:  # noqa: BLE001
                        pass
                run_status = "error"
                emit("error", {"code": "internal_error", "message": f"{type(e).__name__}: {e}"})
            finally:
                if llm is not None:
                    usage_now = llm.usage()
                    svc_metrics.inc("agent_llm_calls_total", usage_now.get("llm_calls", 0))
                    svc_metrics.inc("agent_llm_tokens_total", usage_now.get("total_tokens", 0), {"kind": "total"})
                svc_metrics.inc("agent_runs_total", labels={"status": run_status})
                svc_metrics.observe("agent_run_duration_seconds", time.perf_counter() - started)
                svc_metrics.gauge_add("agent_active_runs", -1)
                self._runs.release()
                handle.events.put(_DONE)

        threading.Thread(target=work, name=f"stream-{thread_id}", daemon=True).start()
        return handle

    def iter_events(self, handle: StreamHandle) -> Iterator[tuple[str, dict[str, Any]] | None]:
        """把队列事件吐出来；空闲超过 HEARTBEAT_S 时产出一个 None（代表心跳）。

        消费方（FastAPI 的 async generator）拿到 None 就写一行 `: ping`。
        """
        while True:
            try:
                item = handle.events.get(timeout=HEARTBEAT_S)
            except queue.Empty:
                yield None
                continue
            if item is _DONE:
                return
            yield item

    def stop_stream(self, handle: StreamHandle) -> None:
        handle.stop.set()

    # ------------------------------------------------------------------
    # 健康检查
    # ------------------------------------------------------------------
    def health(self) -> dict[str, Any]:
        components: dict[str, Any] = {}

        started = time.perf_counter()
        try:
            fetch_one("SELECT 1 AS ok")
            components["mysql"] = {
                "status": "ok",
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "database": self.cfg.db.database,
            }
        except Exception as e:  # noqa: BLE001 - 健康检查要报告而不是抛出
            components["mysql"] = {
                "status": "down",
                "error": type(e).__name__,
                "database": self.cfg.db.database,
            }

        started = time.perf_counter()
        try:
            snap = self._probe_graph().get_state({"configurable": {"thread_id": "__health__"}})
            ok = snap.created_at is None
            components["checkpointer"] = {
                "status": "ok" if ok else "unknown",
                "kind": self.cfg.flow.checkpointer,
                "latency_ms": int((time.perf_counter() - started) * 1000),
            }
        except Exception as e:  # noqa: BLE001
            components["checkpointer"] = {"status": "down", "error": type(e).__name__}

        components["model"] = {
            "status": "ok" if (self.cfg.llm.api_key or self._mock is not None) else "unconfigured",
            "name": self.cfg.llm.model,
            "anchor_date": self.cfg.anchor_date.isoformat(),
        }
        if self._mock is not None:
            components["model"]["mock"] = {
                "delay_ms": self._mock.delay_ms,
                "fail_rate": self._mock.fail_rate,
                "cache_entries": len(self._mock.replay.cache),
            }

        overall = "ok" if all(c.get("status") == "ok" for c in components.values()) else "degraded"
        return {"status": overall, "components": components}
