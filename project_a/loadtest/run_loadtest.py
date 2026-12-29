"""项目 A · 基线压测脚本（JSON 与 SSE 两条路径）。

用法（Gateway 需先启动；Windows PowerShell 写法）：

    $KEY = 'dev-local-key-change-me'
    .venv312/Scripts/python.exe -m project_a.loadtest.run_loadtest `
        --base-url http://127.0.0.1:8082 --api-key $KEY `
        --question "这周投放 ROI 怎么样？" `
        --levels 1,2,4,8,16,32 --requests-per-worker 4

    # 再单独跑一次限流验证（用默认限流配置的网关，比如 :8080）
    .venv312/Scripts/python.exe -m project_a.loadtest.run_loadtest `
        --base-url http://127.0.0.1:8080 --api-key $KEY --limit-probe 10

输出：`project_a/loadtest/reports/loadtest-<时间>.md` 与同名 `.json`。

⚠️ 压测前请把 Agent 服务以 mock 模型启动，避免花钱与网络抖动：
    $env:LLM_MOCK = '1'; $env:LLM_MOCK_DELAY_MS = '50'
    .venv312/Scripts/python.exe -m project_a.service --port 8001
并把 Gateway 的限流调高（或直接用环境变量覆盖）：
    $env:RATE_PER_SECOND = '10000'; $env:RATE_BURST = '10000'
    ./gateway/bin/gateway.exe
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

import httpx

DEFAULT_QUESTION = "这周投放 ROI 怎么样？"


@dataclass
class Sample:
    level: int
    worker: int
    start_ms: float  # 相对本次 level 开始的毫秒
    latency_ms: float
    http_status: int
    business_status: str | None
    error_code: str | None


def _percentile(sorted_values: list[float], p: float) -> float:
    if not sorted_values:
        return 0.0
    idx = max(0, min(len(sorted_values) - 1, math.ceil(p / 100.0 * len(sorted_values)) - 1))
    return sorted_values[idx]


def _one_request(
    client: httpx.Client,
    base_url: str,
    api_key: str,
    question: str,
    mode: str,
    timeout_s: float,
) -> tuple[int, str | None, str | None]:
    """发一次请求，返回 (http_status, business_status, error_code)。"""
    headers = {"X-API-Key": api_key}
    payload = {"question": question, "user_id": "loadtest"}

    if mode == "sse":
        headers["Accept"] = "text/event-stream"
        business_status: str | None = None
        error_code: str | None = None
        with client.stream("POST", f"{base_url}/api/v1/query", headers=headers, json=payload, timeout=timeout_s) as resp:
            if resp.status_code != 200:
                body = resp.read().decode("utf-8", "replace")
                try:
                    error_code = json.loads(body)["error"]["code"]
                except Exception:  # noqa: BLE001
                    error_code = None
                return resp.status_code, None, error_code
            event = None
            for line in resp.iter_lines():
                if line.startswith("event:"):
                    event = line.split(":", 1)[1].strip()
                elif line.startswith("data:") and event in ("final", "clarification", "error"):
                    try:
                        data = json.loads(line.split(":", 1)[1].strip())
                    except Exception:  # noqa: BLE001
                        data = {}
                    if event == "final":
                        business_status = data.get("status", "completed")
                    elif event == "clarification":
                        business_status = "need_clarification"
                    else:
                        business_status = "error"
                        error_code = data.get("code")
                    event = None
            return resp.status_code, business_status, error_code

    resp = client.post(f"{base_url}/api/v1/query", headers=headers, json=payload, timeout=timeout_s)
    if resp.status_code == 200:
        try:
            data = resp.json()
            return 200, data.get("status"), data.get("error_code")
        except Exception:  # noqa: BLE001
            return resp.status_code, None, None
    try:
        error_code = resp.json()["error"]["code"]
    except Exception:  # noqa: BLE001
        error_code = None
    return resp.status_code, None, error_code


def run_level(
    base_url: str,
    api_key: str,
    question: str,
    mode: str,
    level: int,
    requests_per_worker: int,
    timeout_s: float,
) -> list[Sample]:
    samples: list[Sample] = []
    lock = threading.Lock()
    barrier = threading.Barrier(level)
    t0 = time.perf_counter()

    def worker(idx: int) -> None:
        client = httpx.Client(timeout=httpx.Timeout(timeout_s))
        try:
            barrier.wait()
            for _ in range(requests_per_worker):
                started = time.perf_counter()
                rel_start = (started - t0) * 1000.0
                try:
                    status, bstatus, ecode = _one_request(client, base_url, api_key, question, mode, timeout_s)
                except httpx.HTTPError as e:
                    status, bstatus, ecode = 0, None, type(e).__name__
                latency = (time.perf_counter() - started) * 1000.0
                with lock:
                    samples.append(
                        Sample(level=level, worker=idx, start_ms=rel_start, latency_ms=latency,
                               http_status=status, business_status=bstatus, error_code=ecode)
                    )
        finally:
            client.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(level)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return samples


def summarize(samples: list[Sample], base_mean_ms: float | None = None) -> dict:
    lat = sorted(s.latency_ms for s in samples)
    n = len(samples)
    ok = sum(1 for s in samples if s.http_status == 200 and s.error_code in (None, ""))
    by_status: dict[str, int] = {}
    for s in samples:
        key = f"{s.http_status}" if s.error_code in (None, "") else f"{s.http_status}:{s.error_code}"
        by_status[key] = by_status.get(key, 0) + 1
    if n == 0:
        return {}
    total_wall_s = max((s.start_ms + s.latency_ms) for s in samples) / 1000.0
    total_wall_s = max(total_wall_s, 0.001)
    mean_ms = sum(lat) / n
    throughput = n / total_wall_s
    slot_estimate = throughput * base_mean_ms / 1000.0 if base_mean_ms else None
    return {
        "requests": n,
        "ok": ok,
        "ok_rate": ok / n,
        "http_429": sum(1 for s in samples if s.http_status == 429),
        "http_503": sum(1 for s in samples if s.http_status == 503),
        "http_5xx_other": sum(1 for s in samples if 500 <= s.http_status < 600 and s.http_status != 503),
        "http_0": sum(1 for s in samples if s.http_status == 0),
        "status_breakdown": by_status,
        "wall_s": total_wall_s,
        "throughput_rps": throughput,
        "mean_ms": mean_ms,
        "p50_ms": _percentile(lat, 50),
        "p95_ms": _percentile(lat, 95),
        "p99_ms": _percentile(lat, 99),
        "max_ms": lat[-1],
        "slot_estimate": slot_estimate,
    }


def run_limit_probe(base_url: str, api_key: str, count: int) -> dict:
    """并发打 count 次，看默认限流（令牌桶）怎么拒绝：应出现 429 + Retry-After。"""
    results: list[dict] = []
    lock = threading.Lock()
    barrier = threading.Barrier(count)
    question = DEFAULT_QUESTION

    def worker() -> None:
        client = httpx.Client(timeout=httpx.Timeout(30.0))
        try:
            barrier.wait()
            resp = client.post(
                f"{base_url}/api/v1/query",
                headers={"X-API-Key": api_key},
                json={"question": question, "user_id": "loadtest-limit"},
            )
            with lock:
                results.append({
                    "status": resp.status_code,
                    "retry_after": resp.headers.get("Retry-After"),
                    "error_code": (resp.json().get("error") or {}).get("code") if resp.status_code != 200 else None,
                })
        except Exception as e:  # noqa: BLE001
            with lock:
                results.append({"status": 0, "retry_after": None, "error_code": type(e).__name__})
        finally:
            client.close()

    threads = [threading.Thread(target=worker) for _ in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    breakdown: dict[str, int] = {}
    retry_after: set[str] = set()
    for r in results:
        k = str(r["status"])
        breakdown[k] = breakdown.get(k, 0) + 1
        if r["retry_after"]:
            retry_after.add(r["retry_after"])
    return {
        "count": count,
        "status_breakdown": breakdown,
        "retry_after_values": sorted(retry_after),
        "rate_limited": sum(1 for r in results if r["status"] == 429),
    }


def render_report(meta: dict, rows: list[dict], limit_probe: dict | None) -> str:
    lines: list[str] = []
    lines.append("# 项目 A · 基线压测报告")
    lines.append("")
    lines.append(f"> 生成时间：{meta['generated_at']}")
    lines.append(f"> 目标：`{meta['base_url']}` · 模式：`{meta['mode']}` · 问题：{meta['question']}")
    lines.append(f"> mock 延迟：{meta.get('mock_delay_ms', '?')} ms/次 LLM 调用 · 每档每 worker 请求数：{meta['requests_per_worker']} · 超时：{meta['timeout_s']}s")
    lines.append("")
    lines.append("## 结果")
    lines.append("")
    lines.append("| 并发 C | 请求数 | 成功 | 429 | 503 | 其他错误 | 墙钟(s) | 吞吐(req/s) | p50(ms) | p95(ms) | p99(ms) | 均值(ms) | 估算槽位占用 |")
    lines.append("|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for r in rows:
        slot = f"{r['slot_estimate']:.2f}" if r.get("slot_estimate") is not None else "—"
        lines.append(
            f"| {r['level']} | {r['requests']} | {r['ok']} | {r['http_429']} | {r['http_503']} | "
            f"{r['http_5xx_other'] + r['http_0']} | {r['wall_s']:.2f} | {r['throughput_rps']:.2f} | "
            f"{r['p50_ms']:.0f} | {r['p95_ms']:.0f} | {r['p99_ms']:.0f} | {r['mean_ms']:.0f} | {slot} |"
        )
    lines.append("")
    lines.append("读法：")
    lines.append("- **估算槽位占用 = 吞吐 × C=1 时的均值（近似单请求服务时间）**。它停在 ~4 说明 4 个执行槽位已被打满，再加大并发只会排队。")
    lines.append("- C ≤ 4：吞吐随并发近似线性上升，延迟≈单请求服务时间。")
    lines.append("- C > 4：吞吐进入平台（≈ 4 / 单请求服务时间）；延迟随 C 线性增长（排队），符合 Little's law：`L = λ × W`。")
    lines.append("- 429 来自 Gateway 令牌桶；503 来自 Agent 的 `BoundedSemaphore(4)` 拿不到槽位（SSE 路径非阻塞拿槽，满了直接 503；JSON 路径会排队最多 120s）。")
    lines.append("")
    if limit_probe:
        lines.append("## 限流验证（默认令牌桶配置）")
        lines.append("")
        lines.append(f"- 同时发 {limit_probe['count']} 个请求：状态分布 `{json.dumps(limit_probe['status_breakdown'], ensure_ascii=False)}`")
        lines.append(f"- 429 数量：**{limit_probe['rate_limited']}** · `Retry-After` 值：{limit_probe['retry_after_values']}")
        lines.append("- 说明：超出的请求被快速拒绝（429 + Retry-After），不会进入 Agent 占并发槽位。")
        lines.append("")
    lines.append("## 口径与限制")
    lines.append("- 模型是 **mock**（回放 eval 录制缓存 + 固定延迟），延迟数字只反映服务链路与槽位调度，不代表真实 LLM 耗时。")
    lines.append("- 数据库是真实 MySQL mock 库；每次请求都会创建新 thread 并写入 sqlite checkpointer。")
    lines.append("- 压测时 Gateway 的 `RATE_PER_SECOND / RATE_BURST` 已调高，避免 429 掩盖容量结论（限流验证单独跑）。")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="项目 A 基线压测")
    ap.add_argument("--base-url", default="http://127.0.0.1:8080")
    ap.add_argument("--api-key", default="")
    ap.add_argument("--question", default=DEFAULT_QUESTION)
    ap.add_argument("--mode", choices=["json", "sse"], default="json")
    ap.add_argument("--levels", default="1,2,4,8,16,32")
    ap.add_argument("--requests-per-worker", type=int, default=4)
    ap.add_argument("--timeout", type=float, default=180.0)
    ap.add_argument("--report-dir", default=str(Path(__file__).resolve().parent / "reports"))
    ap.add_argument("--limit-probe", type=int, default=0, help="并发发 N 个请求验证限流（不跑压测档位）")
    ap.add_argument("--limit-url", default="", help="可选：另一个默认限流配置的网关地址，压测结束后顺带做限流验证")
    ap.add_argument("--limit-count", type=int, default=10)
    ap.add_argument("--tag", default="")
    args = ap.parse_args()

    if not args.api_key:
        print("缺少 --api-key", file=sys.stderr)
        return 2

    now = datetime.now()
    if args.limit_probe:
        probe = run_limit_probe(args.base_url, args.api_key, args.limit_probe)
        print(json.dumps(probe, ensure_ascii=False, indent=2))
        return 0

    levels = [int(x) for x in args.levels.split(",") if x.strip()]
    rows: list[dict] = []
    all_samples: list[dict] = []
    base_mean_ms: float | None = None
    for level in levels:
        samples = run_level(
            args.base_url, args.api_key, args.question, args.mode,
            level, args.requests_per_worker, args.timeout,
        )
        s = summarize(samples, base_mean_ms=base_mean_ms)
        if base_mean_ms is None:
            # 用最低并发档的均值近似单请求服务时间（无排队时）
            base_mean_ms = s["mean_ms"]
            s["slot_estimate"] = s["throughput_rps"] * base_mean_ms / 1000.0
        s["level"] = level
        rows.append(s)
        all_samples.extend(asdict(x) for x in samples)
        slot = f"{s['slot_estimate']:.2f}" if s.get("slot_estimate") is not None else "—"
        print(
            f"C={level:<3} n={s['requests']:<4} ok={s['ok']:<4} 429={s['http_429']:<3} 503={s['http_503']:<3} "
            f"tput={s['throughput_rps']:.2f}/s p50={s['p50_ms']:.0f}ms p95={s['p95_ms']:.0f}ms "
            f"p99={s['p99_ms']:.0f}ms slot≈{slot}"
        )

    out_dir = Path(args.report_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"loadtest-{now.strftime('%Y%m%d-%H%M%S')}" + (f"-{args.tag}" if args.tag else "")
    md_path = out_dir / f"{stem}.md"
    json_path = out_dir / f"{stem}.json"

    probe = None
    if args.limit_url:
        probe = run_limit_probe(args.limit_url, args.api_key, args.limit_count)
        print(f"限流验证（{args.limit_url}）：{json.dumps(probe, ensure_ascii=False)}")

    meta = {
        "generated_at": now.isoformat(timespec="seconds"),
        "base_url": args.base_url,
        "mode": args.mode,
        "question": args.question,
        "requests_per_worker": args.requests_per_worker,
        "timeout_s": args.timeout,
        "levels": levels,
    }
    md_path.write_text(render_report(meta, rows, probe), encoding="utf-8")
    json_path.write_text(
        json.dumps({"meta": meta, "rows": rows, "limit_probe": probe, "samples": all_samples}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n报告：{md_path}\n原始数据：{json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
