"""项目 A · 可观测性（Langfuse 追踪）

设计原则：**追踪是可选依赖**。

- 没配 `LANGFUSE_PUBLIC_KEY` 时返回一个「空操作 tracer」，所有方法都是 no-op，
  项目照常跑——不能因为追踪服务没起，主流程就挂掉。
- 节点自己调 `tracer.span(...)` / `tracer.generation(...)`，不直接依赖 langfuse SDK，
  这样单测和 eval 回放都不需要网络。

为什么不用 LangChain 的 CallbackHandler 自动埋点：
本项目的图是手写的 StateGraph，自动埋点拿不到「这一步为什么走了这条路」的语义
（比如 SQL 校验失败的具体 code、澄清是第几轮）。手动埋点虽然多写几行，
但 trace 里每个 span 都带业务含义，排查与演示时能直接看清链路。
"""

from __future__ import annotations

import contextlib
from typing import Any

from .config import RuntimeConfig


def _utcnow():
    import datetime as _dt

    return _dt.datetime.now(_dt.timezone.utc)


class NullSpan:
    def update(self, **kwargs: Any) -> None:
        pass

    def end(self, **kwargs: Any) -> None:
        pass


class NullGeneration:
    def end(self, **kwargs: Any) -> None:
        pass

    def update(self, **kwargs: Any) -> None:
        pass


class NullTracer:
    """没配 Langfuse 时的空实现。全部 no-op。"""

    enabled = False

    @contextlib.contextmanager
    def span(self, name: str, **kwargs: Any):
        yield NullSpan()

    def generation(self, name: str, **kwargs: Any) -> NullGeneration:
        return NullGeneration()

    def flush(self) -> None:
        pass

    def trace_url(self) -> str | None:
        return None


class LangfuseTracer:
    """包一层 langfuse，把 trace 生命周期收敛到一处。

    一次提问 = 一条 trace，每个节点 = 一个 span，每次 LLM 调用 = 一条 generation。

    `_span_stack` 让 generation 能挂到**当前所在的节点 span 下**，
    而不是全部平铺在 trace 顶层——否则在 UI 上看不出「这次 LLM 调用属于哪个节点」。
    """

    enabled = True

    def __init__(self, client: Any, host: str):
        self._client = client
        self.host = host
        self._root: Any = None
        self._span_stack: list[Any] = []

    def start_trace(
        self,
        name: str,
        *,
        input: Any = None,
        metadata: dict[str, Any] | None = None,
        tags: list[str] | None = None,
        session_id: str | None = None,
        user_id: str | None = None,
    ) -> None:
        """注意：input / output / metadata / tags 是 trace 的**同级**字段。

        早期版本把所有 kwargs 塞进 `metadata=`，结果 Langfuse 上
        tags 为空、input 变成 `metadata.input`，按标签过滤全部失效——
        UI 上看不出来，只有查 API 才发现。
        """
        try:
            self._root = self._client.trace(
                name=name,
                input=input,
                metadata=metadata or {},
                tags=tags or [],
                session_id=session_id,
                user_id=user_id,
            )
        except Exception:  # noqa: BLE001 - 追踪失败不影响主流程
            self._root = None
        self._span_stack = []

    @contextlib.contextmanager
    def span(self, name: str, **kwargs: Any):
        span = None
        if self._root is not None:
            parent = self._span_stack[-1] if self._span_stack else self._root
            try:
                span = parent.span(name=name, **kwargs)
            except Exception:  # noqa: BLE001
                span = None
        self._span_stack.append(span)
        try:
            yield span or NullSpan()
        finally:
            self._span_stack.pop()
            if span is not None:
                try:
                    span.end()
                except Exception:  # noqa: BLE001
                    pass

    def generation(self, name: str, **kwargs: Any) -> Any:
        if self._root is None:
            return NullGeneration()
        parent = self._span_stack[-1] if self._span_stack and self._span_stack[-1] is not None else self._root
        try:
            return parent.generation(name=name, **kwargs)
        except Exception:  # noqa: BLE001
            return NullGeneration()

    def flush(self) -> None:
        try:
            self._client.flush()
        except Exception:  # noqa: BLE001
            pass

    def trace_url(self) -> str | None:
        try:
            # ★ v2 的正确路径是 /project/{projectId}/traces/{id}；
            # 老的 /trace/{id} 会 307 跳转，直接嵌到消息里点开容易失败。
            if self._root is None:
                return None
            pid = getattr(self._root, "project_id", None) or "proj_shortdrama"
            return f"{self.host}/project/{pid}/traces/{self._root.id}"
        except Exception:  # noqa: BLE001
            return None


class TracedLLM:
    """给 LLM 客户端套一层，把每次调用记成一条 generation。

    只做转发 + 埋点，不改变任何行为——所以 eval 回放时也能正常用
    （ReplayLLM 同样可以被包）。

    记录 prompt 时**默认截断到 2000 字符**：完整 prompt 含整张表结构，
    全量上报会让 Langfuse 变成第二个昂贵存储，而排障时看前 2000 字足够。
    """

    def __init__(self, inner: Any, tracer: Any, *, prompt_preview: int = 2000):
        self.inner = inner
        self.tracer = tracer
        self.prompt_preview = prompt_preview
        self.last_usage: dict[str, Any] = {}

    def _record(
        self,
        name: str,
        system: str,
        user: str,
        out: str | None,
        err: str | None,
        started: Any = None,
    ):
        """记录一次 LLM 调用。

        ★ `start_time` 必须显式传：generation 是在**调用之后**才创建的，
        不传的话 Langfuse 会把「创建时间」当开始时间，所有 generation 的
        latency 都显示 0s，UI 上和父节点的时间轴对不上。
        """
        gen = self.tracer.generation(
            name=name,
            start_time=started,
            input=[
                {"role": "system", "content": (system or "")[: self.prompt_preview]},
                {"role": "user", "content": (user or "")[: self.prompt_preview]},
            ],
            metadata={"model": self.last_usage.get("model")},
        )
        if err:
            gen.end(level="ERROR", status_message=err)
            return
        usage = self.last_usage or {}
        gen.end(
            output=(out or "")[: self.prompt_preview],
            usage={
                "input": usage.get("prompt_tokens", 0),
                "output": usage.get("completion_tokens", 0),
                "unit": "TOKENS",
            },
            model=usage.get("model"),
            metadata={"latency_ms": usage.get("latency_ms")},
        )

    def chat(self, system: str, user: str, **kwargs: Any) -> str:
        started = _utcnow()
        try:
            out = self.inner.chat(system, user, **kwargs)
        except Exception as e:  # noqa: BLE001
            self.last_usage = dict(getattr(self.inner, "last_usage", {}))
            self._record("llm.chat", system, user, None, f"{type(e).__name__}: {e}", started)
            raise
        self.last_usage = dict(getattr(self.inner, "last_usage", {}))
        self._record("llm.chat", system, user, out, None, started)
        return out

    def chat_json(self, system: str, user: str, **kwargs: Any) -> dict[str, Any]:
        started = _utcnow()
        try:
            data = self.inner.chat_json(system, user, **kwargs)
        except Exception as e:  # noqa: BLE001
            self.last_usage = dict(getattr(self.inner, "last_usage", {}))
            self._record("llm.chat_json", system, user, None, f"{type(e).__name__}: {e}", started)
            raise
        self.last_usage = dict(getattr(self.inner, "last_usage", {}))
        self._record("llm.chat_json", system, user, str(data), None, started)
        return data


def build_tracer(cfg: RuntimeConfig) -> Any:
    """按配置返回 LangfuseTracer 或 NullTracer。

    构造时做一次 auth 探活：配置写错立刻降级成 NullTracer，
    而不是每条 trace 都静默丢进黑洞（那种问题最难发现）。
    """
    lf = cfg.langfuse
    if not (lf.public_key and lf.secret_key):
        return NullTracer()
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
            return NullTracer()
        return LangfuseTracer(client, lf.host)
    except Exception:  # noqa: BLE001
        return NullTracer()
