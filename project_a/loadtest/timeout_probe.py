"""③ 超时 / 断线语义探针（集成测试，适合对着运行中的 Gateway + Agent 跑）。

场景：
  A. 客户端断线（mid-stream disconnect）：
     拿到 meta 帧（thread_id）后立即断开连接 → 观察
       1) 客户端看到的状态：GET /query/{tid} 先 in_progress，最终 completed；
       2) Agent 的 agent_active_runs：先 1（仍在跑），最终回到 0（槽位归还）；
       3) 审计行：status=client_disconnected（Gateway 侧感知）。
  B. 慢客户端（slow client）：
     开流后每 0.5s 才读一行 → 服务端应跑完并释放槽位，不被慢客户端拖死。

用法（Windows PowerShell，各开一个窗口；先起 mock agent + 高限流 gateway）：

    # 窗口 A：mock agent
    $env:LLM_MOCK = '1'; $env:LLM_MOCK_DELAY_MS = '500'
    .venv312/Scripts/python.exe -m project_a.service --port 8012

    # 窗口 B：高限流 gateway
    $env:GATEWAY_ADDR = '127.0.0.1:8084'; $env:AGENT_BASE_URL = 'http://127.0.0.1:8012'
    $env:RATE_PER_SECOND = '10000'; $env:RATE_BURST = '10000'
    ./gateway/bin/gateway.exe

    # 窗口 C：跑探针
    $KEY = 'dev-local-key-change-me'
    .venv312/Scripts/python.exe -m project_a.loadtest.timeout_probe `
      --gateway http://127.0.0.1:8084 --agent http://127.0.0.1:8012 --api-key $KEY
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

QUESTION = "这周投放 ROI 怎么样？"


def _active_runs(agent_url: str) -> float | None:
    try:
        txt = httpx.get(f"{agent_url}/metrics", timeout=2).text
    except Exception:  # noqa: BLE001
        return None
    m = re.search(r"^agent_active_runs\s+([0-9.eE+-]+)$", txt, re.MULTILINE)
    return float(m.group(1)) if m else None


def _snapshot(gateway_url: str, api_key: str, thread_id: str) -> str:
    try:
        r = httpx.get(
            f"{gateway_url}/api/v1/query/{thread_id}",
            headers={"X-API-Key": api_key},
            timeout=5,
        )
        if r.status_code == 200:
            return str(r.json().get("status"))
        return f"http_{r.status_code}"
    except Exception as e:  # noqa: BLE001
        return f"err_{type(e).__name__}"


def scenario_disconnect(gateway: str, agent: str, api_key: str) -> dict:
    host = gateway.split("//", 1)[1].split(":", 1)[0]
    port = int(gateway.rsplit(":", 1)[1])

    conn = httpx.Client(timeout=30)
    thread_id = None
    timeline: list[tuple[float, str]] = []

    import http.client

    hc = http.client.HTTPConnection(host, port, timeout=15)
    body = json.dumps({"question": QUESTION, "user_id": "probe-disconnect"})
    hc.request(
        "POST",
        "/api/v1/query",
        body=body,
        headers={
            "X-API-Key": api_key,
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
    )
    resp = hc.getresponse()
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < 10:
        line = resp.fp.readline().decode("utf-8", "replace")
        if line.startswith("data:") and '"thread_id"' in line:
            payload = json.loads(line.split(":", 1)[1].strip())
            thread_id = payload.get("thread_id")
            break
    # 立即粗暴断开（shutdown + close）
    try:
        if hc.sock:
            hc.sock.shutdown(socket.SHUT_RDWR)
    except Exception:  # noqa: BLE001
        pass
    hc.close()

    if not thread_id:
        conn.close()
        return {"error": "no thread_id received"}

    t_disc = time.perf_counter()
    # 观察快照与 active_runs 直到终态（或 20s）
    active_samples: list[float] = []
    final_status = None
    while time.perf_counter() - t_disc < 20:
        st = _snapshot(gateway, api_key, thread_id)
        ar = _active_runs(agent)
        if ar is not None:
            active_samples.append(ar)
        if not timeline or timeline[-1][1] != st:
            timeline.append((round(time.perf_counter() - t_disc, 3), st))
        if st in ("completed", "failed"):
            final_status = st
            break
        time.sleep(0.15)

    # 轮询 active_runs 直到归零（可能滞后于 graph 完成：trace flush 等）
    t_wait = time.perf_counter()
    active_after = _active_runs(agent)
    while active_after not in (0.0, None) and time.perf_counter() - t_wait < 5:
        time.sleep(0.1)
        active_after = _active_runs(agent)
    time_to_zero = round(time.perf_counter() - t_wait, 3) if active_after == 0.0 else None
    conn.close()
    return {
        "thread_id": thread_id,
        "first_snapshot": timeline[0][1] if timeline else None,
        "timeline": timeline,
        "final_status": final_status,
        "active_runs_samples": active_samples[:20],
        "active_runs_after": active_after,
        "active_runs_time_to_zero_s": time_to_zero,
    }


def scenario_slow_client(gateway: str, agent: str, api_key: str) -> dict:
    """开流后故意慢读：服务端应正常跑完、槽位归还。"""
    import http.client

    host = gateway.split("//", 1)[1].split(":", 1)[0]
    port = int(gateway.rsplit(":", 1)[1])

    hc = http.client.HTTPConnection(host, port, timeout=30)
    body = json.dumps({"question": QUESTION, "user_id": "probe-slow"})
    hc.request(
        "POST",
        "/api/v1/query",
        body=body,
        headers={
            "X-API-Key": api_key,
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
    )
    resp = hc.getresponse()
    events: list[str] = []
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < 20:
        line = resp.fp.readline().decode("utf-8", "replace")
        if not line:
            break
        if line.startswith("event:"):
            events.append(line.split(":", 1)[1].strip())
            time.sleep(0.5)  # 慢读：每个事件等 0.5s 才继续
        if events and events[-1] in ("final", "clarification", "error"):
            break
    elapsed = time.perf_counter() - t0
    hc.close()
    t_wait = time.perf_counter()
    active_after = _active_runs(agent)
    while active_after not in (0.0, None) and time.perf_counter() - t_wait < 5:
        time.sleep(0.1)
        active_after = _active_runs(agent)
    return {
        "events": events,
        "elapsed_s": round(elapsed, 2),
        "active_runs_after": active_after,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gateway", default="http://127.0.0.1:8084")
    ap.add_argument("--agent", default="http://127.0.0.1:8012")
    ap.add_argument("--api-key", required=True)
    ap.add_argument("--report-dir", default=str(Path(__file__).resolve().parent / "reports"))
    ap.add_argument("--gateway-log", default="", help="可选：gateway 日志路径，用来核对审计行 status")
    args = ap.parse_args()

    disc = scenario_disconnect(args.gateway, args.agent, args.api_key)
    slow = scenario_slow_client(args.gateway, args.agent, args.api_key)

    if args.gateway_log and disc.get("thread_id"):
        try:
            for line in Path(args.gateway_log).read_text(encoding="utf-8", errors="replace").splitlines():
                if disc["thread_id"] in line and '"path":"/api/v1/query"' in line:
                    disc["audit_line_status"] = json.loads(line).get("status")
                    disc["audit_line_latency_ms"] = json.loads(line).get("latency_ms")
        except Exception as e:  # noqa: BLE001
            disc["audit_line_status"] = f"read_error:{type(e).__name__}"

    now = datetime.now()
    out = {"generated_at": now.isoformat(timespec="seconds"), "disconnect": disc, "slow_client": slow}
    out_dir = Path(args.report_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"timeout-probe-{now.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    print(f"\n写入：{path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
