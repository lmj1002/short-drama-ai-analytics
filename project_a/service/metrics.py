"""项目 A · 极简 Prometheus 文本指标（不引 prometheus_client 依赖）。

只支持 counter / gauge / histogram（固定桶），输出 Prometheus text exposition
v0.0.4。与 `gateway/internal/metrics` 同一套思路：先有可观测，再谈换库。

指标口径：
- `agent_active_runs`：当前占着执行槽位的 run 数（含流式工作线程）
- `agent_runs_total{status}`：按终态计数 completed / need_clarification / failed / error
- `agent_run_duration_seconds`：从拿到槽位到 run 结束（含排队后的执行时间）
- `agent_queue_wait_seconds`：JSON 路径等 `BoundedSemaphore` 的时间
- `agent_slot_rejected_total{path}`：拿不到槽位被拒（json 等 120s 超时 / sse 立即 503）
- `agent_llm_calls_total` / `agent_llm_tokens_total{kind="total"}`：整次 run 的累计
- `agent_http_requests_total{route,http_status}` / `agent_http_request_duration_seconds{route}`：
  FastAPI 层请求计数与耗时（流式请求只计到响应头返回，不代表整条流时长）
"""

from __future__ import annotations

import threading

_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300)


def _label_str(labels: dict[str, str] | None) -> str:
    if not labels:
        return ""
    parts = []
    for k in sorted(labels):
        v = str(labels[k]).replace("\\", "\\\\").replace('"', '\\"')
        parts.append(f'{k}="{v}"')
    return "{" + ",".join(parts) + "}"


class _Hist:
    __slots__ = ("counts", "sum", "count")

    def __init__(self) -> None:
        self.counts = [0] * len(_BUCKETS)
        self.sum = 0.0
        self.count = 0

    def observe(self, value: float) -> None:
        for i, b in enumerate(_BUCKETS):
            if value <= b:
                self.counts[i] += 1
        self.sum += value
        self.count += 1


class Registry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[tuple[str, str], float] = {}
        self._gauges: dict[tuple[str, str], float] = {}
        self._hists: dict[tuple[str, str], _Hist] = {}
        self._types: dict[str, str] = {}

    def _declare(self, name: str, typ: str) -> None:
        self._types.setdefault(name, typ)

    def inc(self, name: str, value: float = 1.0, labels: dict[str, str] | None = None) -> None:
        with self._lock:
            self._declare(name, "counter")
            key = (name, _label_str(labels))
            self._counters[key] = self._counters.get(key, 0.0) + value

    def gauge_add(self, name: str, delta: float, labels: dict[str, str] | None = None) -> None:
        with self._lock:
            self._declare(name, "gauge")
            key = (name, _label_str(labels))
            self._gauges[key] = self._gauges.get(key, 0.0) + delta

    def observe(self, name: str, value: float, labels: dict[str, str] | None = None) -> None:
        with self._lock:
            self._declare(name, "histogram")
            key = (name, _label_str(labels))
            h = self._hists.get(key)
            if h is None:
                h = _Hist()
                self._hists[key] = h
            h.observe(value)

    def render(self) -> str:
        with self._lock:
            lines: list[str] = []
            for name in sorted(self._types):
                typ = self._types[name]
                lines.append(f"# TYPE {name} {typ}")
                if typ == "counter":
                    for (n, lab), v in sorted(self._counters.items()):
                        if n == name:
                            lines.append(f"{n}{lab} {v:g}")
                elif typ == "gauge":
                    for (n, lab), v in sorted(self._gauges.items()):
                        if n == name:
                            lines.append(f"{n}{lab} {v:g}")
                elif typ == "histogram":
                    for (n, lab), h in sorted(self._hists.items()):
                        if n != name:
                            continue
                        base = lab[:-1] + "," if lab else "{"
                        for i, b in enumerate(_BUCKETS):
                            lines.append(f"{n}_bucket{base}le=\"{b:g}\"}} {h.counts[i]}")
                        lines.append(f"{n}_bucket{base}le=\"+Inf\"}} {h.count}")
                        lines.append(f"{n}_sum{lab} {h.sum:g}")
                        lines.append(f"{n}_count{lab} {h.count}")
            return "\n".join(lines) + ("\n" if lines else "")


REGISTRY = Registry()


def inc(name: str, value: float = 1.0, labels: dict[str, str] | None = None) -> None:
    REGISTRY.inc(name, value, labels)


def gauge_add(name: str, delta: float, labels: dict[str, str] | None = None) -> None:
    REGISTRY.gauge_add(name, delta, labels)


def observe(name: str, value: float, labels: dict[str, str] | None = None) -> None:
    REGISTRY.observe(name, value, labels)


def render() -> str:
    return REGISTRY.render()
