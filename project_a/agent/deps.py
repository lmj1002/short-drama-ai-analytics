"""项目 A · 依赖注入容器

节点不直接 new LLM / DB，全部由这里注入。好处：
- eval 时可以把 LLM 换成录制好的「回放客户端」，同一批 golden query 跑起来零成本、可复现；
- 单测不依赖网络与数据库。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol

from .config import RuntimeConfig
from .db import ExecResult, fetch_all, fetch_one, run_select
from .llm import LLMClient
from .tracing import NullTracer, TracedLLM, build_tracer


class LLMLike(Protocol):
    last_usage: dict[str, Any]

    def chat(self, system: str, user: str, *, json_mode: bool = False, temperature: float | None = None) -> str: ...

    def chat_json(
        self, system: str, user: str, *, temperature: float | None = None, retries: int = 1
    ) -> dict[str, Any]: ...


class DBLike(Protocol):
    def run_select(self, sql: str) -> ExecResult: ...

    def fetch_all(self, sql: str, params: tuple | None = None) -> list[dict[str, Any]]: ...

    def fetch_one(self, sql: str, params: tuple | None = None) -> dict[str, Any] | None: ...


class RealDB:
    def __init__(self, cfg: RuntimeConfig):
        self.cfg = cfg

    def run_select(self, sql: str) -> ExecResult:
        return run_select(sql, self.cfg.db)

    def fetch_all(self, sql: str, params: tuple | None = None) -> list[dict[str, Any]]:
        return fetch_all(sql, params, self.cfg.db)

    def fetch_one(self, sql: str, params: tuple | None = None) -> dict[str, Any] | None:
        return fetch_one(sql, params, self.cfg.db)


@dataclass
class Deps:
    cfg: RuntimeConfig
    llm: LLMLike
    db: DBLike
    tracer: Any = None

    def __post_init__(self) -> None:
        if self.tracer is None:
            self.tracer = NullTracer()

    @property
    def anchor_date(self) -> date:
        return self.cfg.anchor_date

    @classmethod
    def real(cls, cfg: RuntimeConfig | None = None, tracing: bool = True) -> "Deps":
        """`tracing=False` 时完全不碰 Langfuse —— 连 auth_check 都不发。

        之前的写法是先 `Deps.real()` 再覆盖 `deps.tracer = NullTracer()`，
        但构造时已经向 Langfuse 发了一次请求，服务没起就会打印
        "Unexpected error occurred ... langfuse.com/support" 干扰输出。
        """
        cfg = cfg or RuntimeConfig.load()
        tracer = build_tracer(cfg) if tracing else NullTracer()
        llm: Any = LLMClient(cfg.llm)
        # 有 tracer 时给 LLM 套一层，把每次调用记成 generation（含 token 与耗时）
        if getattr(tracer, "enabled", False):
            llm = TracedLLM(llm, tracer)
        return cls(cfg=cfg, llm=llm, db=RealDB(cfg), tracer=tracer)


def traced(deps: "Deps", node_name: str):
    """节点级追踪装饰器工厂。

    统一处理：span 创建、耗时、异常记录、以及把节点返回的 errors 写进 span。
    节点内部不用关心追踪，只管返回 state 更新。
    """

    def decorator(fn):
        def wrapper(state: dict[str, Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
            import time

            tracer = getattr(deps, "tracer", None)
            if tracer is None or not getattr(tracer, "enabled", False):
                return fn(state, *args, **kwargs)

            started = time.time()
            with tracer.span(
                node_name,
                input={
                    "query": state.get("original_query"),
                    "clarification_round": state.get("clarification_round", 0),
                    "sql_retry_count": state.get("sql_retry_count", 0),
                },
            ) as span:
                try:
                    result = fn(state, *args, **kwargs)
                except Exception as e:  # noqa: BLE001 - 记录后原样抛出
                    span.update(level="ERROR", status_message=f"{type(e).__name__}: {e}")
                    raise
                span.update(
                    output={
                        "keys": sorted(result.keys()),
                        "errors": [e.get("code") for e in (result.get("validation_errors") or [])][:5]
                        + [e.get("code") for e in (result.get("sql_validation_errors") or [])][:5]
                        + [e.get("code") for e in (result.get("sql_execution_errors") or [])][:5],
                    },
                    metadata={"elapsed_ms": int((time.time() - started) * 1000)},
                )
                return result

        wrapper.__name__ = getattr(fn, "__name__", "node")
        return wrapper

    return decorator


def trace(node: str, **fields: Any) -> dict[str, Any]:
    """构造一条 node_trace 记录（各节点统一调用，保证格式一致）。"""
    return {"node": node, **fields}
