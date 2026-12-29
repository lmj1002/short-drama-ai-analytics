"""负载测试 / 故障注入用的 Mock LLM。

**默认关闭**：只有显式设置 `LLM_MOCK=1` 时才启用，生产路径仍走真实 `LLMClient`。

数据来源是 eval 的录制缓存（`project_a/eval/.llm_cache.jsonl`）：
同一 `(model, system, user, json_mode)` 的请求直接回放，不调外部模型网关。
这样压测可复现、零成本，也不会因为限流/网络抖动污染延迟数据。

可注入（环境变量）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `LLM_MOCK` | 空 | `1/true/yes` 时启用 |
| `LLM_MOCK_DELAY_MS` | `0` | 每次 chat 的固定延迟，模拟 LLM 耗时 |
| `LLM_MOCK_FAIL_RATE` | `0` | 每次 chat 抛 `LLMError` 的概率（0~1） |
| `LLM_MOCK_SEED` | `42` | 失败注入的随机种子，保证可复现 |
| `LLM_MOCK_CACHE` | `project_a/eval/.llm_cache.jsonl` | 回放缓存路径 |
| `LLM_MOCK_MODEL` | 当前 `LLM_MODEL` | 用哪个模型的录制记录 |

注意：一个实例只服务一个请求（`last_usage` 是实例字段），不要跨请求共享。
缓存的只读字典放在 `MockReplay` 里共享，加载一次。
"""

from __future__ import annotations

import os
import random
import threading
import time
from pathlib import Path
from typing import Any

from ..agent.llm import LLMError, _extract_json
from ..eval.replay import ReplayLLM, _key

_ROOT = Path(__file__).resolve().parents[2]


class MockReplay:
    """加载一次的只读缓存（跨请求共享）。"""

    def __init__(self, cache_path: Path, model: str):
        replay = ReplayLLM(cache_path, model=model)
        self.cache: dict[str, dict[str, Any]] = replay.cache
        self.models: set[str] = set(replay.models)
        self.model = model

    def lookup(self, system: str, user: str, json_mode: bool) -> dict[str, Any]:
        key = _key(system, user, json_mode, self.model)
        rec = self.cache.get(key)
        if rec is None:
            other = sorted(self.models - {self.model})
            hint = f"；缓存里只有这些模型的记录：{', '.join(other)}" if other else ""
            raise LLMError(
                f"[mock] 回放缓存未命中（模型={self.model}）。"
                f"负载测试只能用已录制的问答，换问题前先 --record{hint}"
            )
        return rec


class MockLLM:
    """单请求使用的回放 + 延迟/失败注入。"""

    def __init__(self, replay: MockReplay, *, delay_ms: float = 0.0, fail_rate: float = 0.0, seed: int = 42):
        self._replay = replay
        self.delay_ms = max(0.0, float(delay_ms))
        self.fail_rate = min(1.0, max(0.0, float(fail_rate)))
        self._rng = random.Random(seed)
        self._rng_lock = threading.Lock()
        self.last_usage: dict[str, Any] = {}

    # ------------------------------------------------------------------
    def _sleep(self) -> None:
        if self.delay_ms > 0:
            time.sleep(self.delay_ms / 1000.0)

    def _maybe_fail(self) -> None:
        if self.fail_rate <= 0:
            return
        with self._rng_lock:
            hit = self._rng.random() < self.fail_rate
        if hit:
            raise LLMError("[mock] injected failure")

    def chat(
        self,
        system: str,
        user: str,
        *,
        json_mode: bool = False,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        self._sleep()
        self._maybe_fail()
        rec = self._replay.lookup(system, user, json_mode)
        usage = dict(rec.get("usage") or {})
        usage["latency_ms"] = int(self.delay_ms)
        usage["mock"] = True
        self.last_usage = usage
        return rec["response"]

    def chat_json(
        self,
        system: str,
        user: str,
        *,
        temperature: float | None = None,
        retries: int = 1,
    ) -> dict[str, Any]:
        """与 ReplayLLM.chat_json 相同的重试路径（含预算放大），但每次 chat 都带 mock 延迟。"""
        last_err: Exception | None = None
        prompt = user
        budget = 6000
        for _ in range(retries + 1):
            raw = self.chat(system, prompt, json_mode=True, temperature=temperature, max_tokens=budget)
            try:
                return _extract_json(raw)
            except Exception as e:  # noqa: BLE001
                last_err = e
                budget = int(budget * 1.8)
                prompt = (
                    f"{user}\n\n"
                    f"上一次输出无法解析为 JSON 对象（{e}）。"
                    f"只返回合法的 JSON，不要任何解释或 markdown 代码围栏。"
                    f"如果是因为内容过长被截断，请精简 SQL 的换行与缩进后重新输出。"
                )
        raise LLMError(f"JSON 解析失败：{last_err}")


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


class MockConfig:
    """一次进程启动时解析出的 mock 配置；未启用时为 None。"""

    def __init__(self, cache_path: Path, model: str, delay_ms: float, fail_rate: float, seed: int):
        self.replay = MockReplay(cache_path, model)
        self.delay_ms = delay_ms
        self.fail_rate = fail_rate
        self.seed = seed

    @classmethod
    def from_env(cls, llm_cfg: Any) -> "MockConfig | None":
        if not _env_flag("LLM_MOCK"):
            return None
        cache = os.environ.get("LLM_MOCK_CACHE") or str(_ROOT / "project_a" / "eval" / ".llm_cache.jsonl")
        model = os.environ.get("LLM_MOCK_MODEL") or llm_cfg.model
        try:
            delay_ms = float(os.environ.get("LLM_MOCK_DELAY_MS", "0"))
        except ValueError:
            delay_ms = 0.0
        try:
            fail_rate = float(os.environ.get("LLM_MOCK_FAIL_RATE", "0"))
        except ValueError:
            fail_rate = 0.0
        try:
            seed = int(os.environ.get("LLM_MOCK_SEED", "42"))
        except ValueError:
            seed = 42
        return cls(Path(cache), model, delay_ms, fail_rate, seed)

    def new_llm(self) -> MockLLM:
        """每个请求新建一个（last_usage / 随机数都是实例字段）。"""
        return MockLLM(self.replay, delay_ms=self.delay_ms, fail_rate=self.fail_rate, seed=self.seed)
