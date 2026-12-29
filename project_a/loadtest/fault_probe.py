"""④ 故障注入 + 幂等/恢复探针（脚本自己起停一个专用 Agent 进程）。

场景：
  S1 mid-run crash：SSE 开流拿到 thread_id 后 `kill -9` Agent → 重启 → 查快照 / 尝试 resume
  S2 awaiting 崩溃恢复：thread 停在「等澄清」→ `kill -9` → 重启 → 快照仍是 need_clarification → resume 成功完成
  S3 幂等保护：对已完成的 thread 再次 resume → 409 not_awaiting_clarification；不存在的 thread → 404

用法：
    .venv312/Scripts/python.exe -m project_a.loadtest.fault_probe
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
# Windows 虚拟环境的解释器在 Scripts\python.exe
PY = ROOT / ".venv312" / "Scripts" / "python.exe"
QUESTION_ROI = "这周投放 ROI 怎么样？"          # 单轮完成
QUESTION_CLARIFY = "这周表现最好的十部剧是哪些？"  # 需要一轮澄清


class AgentProc:
    def __init__(self, port: int, delay_ms: int, cp_path: Path, log_path: Path):
        self.port = port
        self.delay_ms = delay_ms
        self.cp_path = cp_path
        self.log_path = log_path
        self.proc: subprocess.Popen | None = None
        self._log = None

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        env = dict(os.environ)
        env.update({
            "LLM_MOCK": "1",
            "LLM_MOCK_DELAY_MS": str(self.delay_ms),
            "CHECKPOINT_SQLITE": str(self.cp_path),
            # 探针不写 Langfuse，避免 flush 延迟干扰崩溃恢复的观测
            "LANGFUSE_PUBLIC_KEY": "",
            "LANGFUSE_SECRET_KEY": "",
        })
        self._log = self.log_path.open("a", encoding="utf-8")
        self.proc = subprocess.Popen(
            [str(PY), "-m", "project_a.service", "--port", str(self.port)],
            cwd=str(ROOT), env=env, stdout=self._log, stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                if httpx.get(f"{self.base}/api/v1/health", timeout=1).status_code == 200:
                    return
            except Exception:  # noqa: BLE001
                pass
            if self.proc.poll() is not None:
                raise RuntimeError(f"agent exited early with {self.proc.returncode}; see {self.log_path}")
            time.sleep(0.2)
        raise TimeoutError("agent did not become healthy in 20s")

    def kill9(self) -> None:
        if self.proc is None:
            return
        self.proc.kill()  # SIGKILL，模拟进程硬崩
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        self.proc = None
        # 等端口释放
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                httpx.get(f"{self.base}/api/v1/health", timeout=0.3)
            except Exception:  # noqa: BLE001
                break
            time.sleep(0.1)
        if self._log:
            self._log.close()
            self._log = None

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=5)
        if self._log:
            self._log.close()
            self._log = None


def _open_sse_and_get_thread(port: int, question: str) -> tuple[str | None, http.client.HTTPConnection]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    conn.request(
        "POST", "/api/v1/query",
        body=json.dumps({"question": question, "user_id": "fault-probe"}),
        headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
    )
    resp = conn.getresponse()
    thread_id = None
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < 10:
        line = resp.fp.readline().decode("utf-8", "replace")
        if not line:
            break
        if line.startswith("data:") and '"thread_id"' in line:
            thread_id = json.loads(line.split(":", 1)[1].strip()).get("thread_id")
            break
    return thread_id, conn


def _snapshot(agent: AgentProc, thread_id: str) -> dict:
    try:
        r = httpx.get(f"{agent.base}/api/v1/query/{thread_id}", timeout=10)
        if r.status_code == 200:
            d = r.json()
            return {"http": 200, "status": d.get("status"), "final_answer": (d.get("final_answer") or "")[:60]}
        return {"http": r.status_code, "error": r.json().get("error", {}).get("code")}
    except Exception as e:  # noqa: BLE001
        return {"http": 0, "error": type(e).__name__}


def _resume(agent: AgentProc, thread_id: str, answer: str) -> dict:
    try:
        r = httpx.post(f"{agent.base}/api/v1/query/{thread_id}/resume", json={"answer": answer}, timeout=60)
        body = r.json()
        return {
            "http": r.status_code,
            "status": body.get("status"),
            "error_code": (body.get("error") or {}).get("code") or body.get("error_code"),
        }
    except Exception as e:  # noqa: BLE001
        return {"http": 0, "error": type(e).__name__}


def scenario_midrun_crash(agent: AgentProc) -> dict:
    out: dict = {}
    tid, conn = _open_sse_and_get_thread(agent.port, QUESTION_ROI)
    out["thread_id"] = tid
    if not tid:
        conn.close()
        return {"error": "no thread_id"}
    time.sleep(1.2)  # 让图跑 1~2 个节点（写 checkpoint）后再杀
    agent.kill9()
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass
    out["killed"] = True
    # 确认进程真的挂了
    try:
        httpx.get(f"{agent.base}/api/v1/health", timeout=0.5)
        out["health_after_kill"] = "still_up"
    except Exception:  # noqa: BLE001
        out["health_after_kill"] = "down"

    agent.start()
    out["health_after_restart"] = "ok"
    out["snapshot_after_restart"] = _snapshot(agent, tid)
    out["resume_after_restart"] = _resume(agent, tid, "x")
    # 再查一次快照确认状态没有变化
    out["snapshot_after_resume_attempt"] = _snapshot(agent, tid)
    return out


def scenario_awaiting_crash(agent: AgentProc) -> dict:
    out: dict = {}
    r = httpx.post(f"{agent.base}/api/v1/query", json={"question": QUESTION_CLARIFY, "user_id": "fault-probe"}, timeout=30)
    d = r.json()
    tid = d.get("thread_id")
    out["initial"] = {"http": r.status_code, "status": d.get("status"), "thread_id": tid}
    if d.get("status") != "need_clarification" or not tid:
        return out

    agent.kill9()
    agent.start()
    out["snapshot_after_restart"] = _snapshot(agent, tid)
    out["resume_after_restart"] = _resume(agent, tid, "ctr")
    out["snapshot_after_resume"] = _snapshot(agent, tid)
    out["duplicate_resume_after_complete"] = _resume(agent, tid, "ctr")
    return out


def scenario_idempotency(agent: AgentProc) -> dict:
    out: dict = {}
    r = httpx.post(f"{agent.base}/api/v1/query", json={"question": QUESTION_ROI, "user_id": "fault-probe"}, timeout=60)
    d = r.json()
    tid = d.get("thread_id")
    out["initial"] = {"http": r.status_code, "status": d.get("status"), "thread_id": tid}
    out["resume_completed_thread"] = _resume(agent, tid, "x")
    out["resume_missing_thread"] = _resume(agent, "does-not-exist", "x")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8013)
    ap.add_argument("--delay-ms", type=int, default=800)
    ap.add_argument("--report-dir", default=str(Path(__file__).resolve().parent / "reports"))
    args = ap.parse_args()

    tmp_dir = Path(tempfile.gettempdir())
    cp_path = tmp_dir / f"fault-probe-{args.port}.sqlite"
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(cp_path) + suffix)
        if p.exists():
            p.unlink()
    log_path = tmp_dir / f"fault-probe-agent-{args.port}.log"

    agent = AgentProc(args.port, args.delay_ms, cp_path, log_path)
    result: dict = {"generated_at": datetime.now().isoformat(timespec="seconds"), "delay_ms": args.delay_ms}
    try:
        agent.start()
        result["S1_midrun_crash"] = scenario_midrun_crash(agent)
        result["S2_awaiting_crash"] = scenario_awaiting_crash(agent)
        result["S3_idempotency"] = scenario_idempotency(agent)
    finally:
        agent.stop()

    out_dir = Path(args.report_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"fault-probe-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print(f"\n写入：{path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
