"""项目 A · FastAPI 应用

只做 HTTP 协议转换，业务逻辑全在 `runtime.AgentRuntime`。

接口（由 Gateway 转发给前端，前端不直连本服务）：

    POST /api/v1/query                  {question, user_id?}
    POST /api/v1/query/{thread_id}/resume {answer, user_id?}
    GET  /api/v1/query/{thread_id}      对账：读 thread 最后快照
    GET  /api/v1/health

`POST` 两个接口按 `Accept: text/event-stream` 协商：
- 命中 → SSE 事件流（meta/progress/clarification/final/error）
- 否则 → 现有整包 JSON 响应（一字未改）
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import metrics as svc_metrics
from .runtime import (
    AgentRuntime,
    NotAwaitingClarification,
    ServiceBusy,
    StreamHandle,
    ThreadNotFound,
)

log = logging.getLogger("project_a.service")


class QueryRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    user_id: str | None = Field(default=None, max_length=128)


class ResumeRequest(BaseModel):
    answer: str = Field(min_length=1, max_length=2000)
    user_id: str | None = Field(default=None, max_length=128)


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


def _wants_sse(request: Request) -> bool:
    """手写判断而不是 `request.headers["accept"] == ...`。

    浏览器 `fetch` 默认 Accept 是 `*/*`，追加 `text/event-stream` 后通常是
    `text/event-stream, */*`；按媒体类型包含关系判断最稳。
    """
    accept = request.headers.get("accept", "").lower()
    return "text/event-stream" in accept


def _sse_frame(event: str, payload: Any) -> str:
    """单帧 SSE。data 用单行 JSON：JSON 序列化保证不含裸换行，
    反过来避免前端要处理多行 data 拼接。"""
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


_PING = ": ping\n\n"


async def _render_stream(rt: AgentRuntime, handle: StreamHandle, request: Request) -> AsyncIterator[str]:
    """把运行时的事件队列转成 SSE 文本。

    ★ 关键：图的执行在工作线程里，这里只是从队列取。取队列用
    `asyncio.to_thread`，否则 `queue.get(timeout)` 会阻塞整个事件循环 ——
    那样连心跳、连其它请求都会被卡住。
    """
    import asyncio

    try:
        it = rt.iter_events(handle)
        while True:
            # 客户端断开：停止工作线程（它会在下一个节点边界退出），结束生成器。
            if await request.is_disconnected():
                rt.stop_stream(handle)
                return
            item = await asyncio.to_thread(next, it, _SENTINEL)
            if item is _SENTINEL:
                return
            if item is None:
                yield _PING
                continue
            name, payload = item
            yield _sse_frame(name, payload)
    finally:
        # 无论正常结束、客户端断线还是异常，工作线程都必须被告知收尾，
        # 否则它会把 `_DONE` 塞进没人读的队列，并发槽位被白白占着。
        rt.stop_stream(handle)


_SENTINEL = object()


def _trace_fields(request: Request) -> dict[str, str]:
    """从 Gateway 透传的请求头里取关联 ID（W3C traceparent + 审计 trace_id）。"""
    out: dict[str, str] = {}
    if tp := request.headers.get("traceparent"):
        out["traceparent"] = tp
    if rid := request.headers.get("x-request-id"):
        out["gateway_trace_id"] = rid
    return out


def _route_label(request: Request) -> str:
    p = request.url.path
    if p == "/api/v1/query":
        return "query"
    if p.startswith("/api/v1/query/") and p.endswith("/resume"):
        return "resume"
    if p.startswith("/api/v1/query/") and request.method == "GET":
        return "snapshot"
    if p == "/api/v1/health":
        return "health"
    if p == "/metrics":
        return "metrics"
    return "other"


def create_app(runtime: AgentRuntime | None = None) -> FastAPI:
    app = FastAPI(title="project-a agent service", version="1.1.0")
    app.state.runtime = runtime or AgentRuntime()

    @app.middleware("http")
    async def _http_metrics(request: Request, call_next):  # type: ignore[no-untyped-def]
        started = time.perf_counter()
        response = await call_next(request)
        route = _route_label(request)
        svc_metrics.observe("agent_http_request_duration_seconds", time.perf_counter() - started, {"route": route})
        svc_metrics.inc(
            "agent_http_requests_total",
            labels={"route": route, "http_status": str(response.status_code)},
        )
        return response

    def _rt(request: Request) -> AgentRuntime:
        return request.app.state.runtime

    def _stream_response(rt: AgentRuntime, handle: StreamHandle, request: Request) -> StreamingResponse:
        return StreamingResponse(
            _render_stream(rt, handle, request),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    @app.post("/api/v1/query")
    def query(req: QueryRequest, request: Request) -> Any:
        rt = _rt(request)
        trace = _trace_fields(request)
        if _wants_sse(request):
            try:
                handle = rt.submit_stream(req.question, req.user_id, trace=trace)
            except ServiceBusy as e:
                return _error(503, "service_busy", str(e))
            return _stream_response(rt, handle, request)

        try:
            outcome, usage = rt.submit(req.question, req.user_id, trace=trace)
        except ServiceBusy as e:
            return _error(503, "service_busy", str(e))
        except Exception as e:  # noqa: BLE001 - 图内部异常也要变成 500 而不是连接断开
            log.exception("query failed")
            return _error(500, "internal_error", f"{type(e).__name__}: {e}")

        body = outcome.to_dict()
        body["usage"] = usage
        return body

    @app.post("/api/v1/query/{thread_id}/resume")
    def resume(thread_id: str, req: ResumeRequest, request: Request) -> Any:
        rt = _rt(request)
        trace = _trace_fields(request)
        if _wants_sse(request):
            try:
                handle = rt.resume_stream(thread_id, req.answer, req.user_id, trace=trace)
            except ThreadNotFound:
                return _error(404, "thread_not_found", f"thread {thread_id} 不存在")
            except NotAwaitingClarification:
                return _error(409, "not_awaiting_clarification", "该会话已结束或当前没有待回答的澄清")
            except ServiceBusy as e:
                return _error(503, "service_busy", str(e))
            return _stream_response(rt, handle, request)

        try:
            outcome, usage = rt.resume(thread_id, req.answer, req.user_id, trace=trace)
        except ThreadNotFound:
            return _error(404, "thread_not_found", f"thread {thread_id} 不存在")
        except NotAwaitingClarification:
            return _error(409, "not_awaiting_clarification", "该会话已结束或当前没有待回答的澄清")
        except ServiceBusy as e:
            return _error(503, "service_busy", str(e))
        except Exception as e:  # noqa: BLE001
            log.exception("resume failed")
            return _error(500, "internal_error", f"{type(e).__name__}: {e}")

        body = outcome.to_dict()
        body["usage"] = usage
        return body

    @app.get("/api/v1/query/{thread_id}")
    def snapshot(thread_id: str, request: Request) -> Any:
        """对账：SSE 断线后客户端用它确认服务端最终状态。只读，不推进图。"""
        try:
            outcome = _rt(request).snapshot(thread_id)
        except ThreadNotFound:
            return _error(404, "thread_not_found", f"thread {thread_id} 不存在")
        return JSONResponse(status_code=200, content=outcome.to_dict())

    @app.get("/api/v1/health")
    def health(request: Request) -> Any:
        report = _rt(request).health()
        return JSONResponse(status_code=200 if report["status"] == "ok" else 503, content=report)

    @app.get("/metrics")
    def metrics_endpoint() -> PlainTextResponse:
        """Prometheus 文本指标（不鉴权，由 Gateway 之外的内网/本机抓取）。"""
        return PlainTextResponse(
            svc_metrics.render(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    return app


def app_factory() -> FastAPI:
    """uvicorn 的字符串入口：`uvicorn project_a.service.app:app_factory --factory`。"""
    return create_app()
