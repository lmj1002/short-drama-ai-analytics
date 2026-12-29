"""项目 A · LLM 录制 / 回放

目的：让 eval **可复现、可重复跑、不重复花钱**。

- `RecordingLLM`：包住真实客户端，把 (model, system, user, json_mode) 的哈希键 → 响应写进 jsonl；
- `ReplayLLM`：只读缓存，命中即返回，未命中直接报错（宁可失败也不要静默走真模型）。

用法：
    python -m project_a.eval.run_eval --record   # 走真模型并录制
    python -m project_a.eval.run_eval --replay   # 只回放

★ 缓存键**包含模型名**（2026-11 修正）。

之前不含模型名，导致一个很隐蔽的错误：换模型后跑 `--replay`，
系统会**静默返回上一个模型的答案**，但 eval 报告上写的是新模型的名字——
分数归属完全错了，而且不报错。这类"看起来跑通了"的假数据比崩溃危险得多。

现在换模型 → 键不匹配 → 明确报「该模型没有缓存」，逼你重录。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from ..agent.llm import LLMClient, LLMError, _extract_json

# 缓存文件里没有模型名时用的占位符（历史数据）
UNKNOWN_MODEL = "unknown"


def _key(system: str, user: str, json_mode: bool, model: str = "") -> str:
    """缓存键 = 模型 + system + user + json_mode。

    为什么不含 temperature / max_tokens：它们是**调用参数**，不是**问题内容**。
    同一个问题在同一模型下换参数，语义上仍是同一条用例，应当命中同一条记录。
    （预算放大重试的那条会因为 prompt 尾部被追加错误信息而自然分开。）
    """
    h = hashlib.sha256()
    h.update((model or UNKNOWN_MODEL).encode("utf-8"))
    h.update(b"\x00")
    h.update(system.encode("utf-8"))
    h.update(b"\x00")
    h.update(user.encode("utf-8"))
    h.update(b"\x01" if json_mode else b"\x00")
    return h.hexdigest()[:32]


def migrate_cache(path: Path) -> tuple[int, int]:
    """把旧缓存（键不含模型名）重算成新键。

    能这么做的前提：每条记录都存了 `usage.model`。
    返回 (迁移条数, 跳过条数)。
    """
    p = Path(path)
    if not p.exists():
        return (0, 0)

    migrated, skipped = 0, 0
    out: list[dict[str, Any]] = []
    seen: dict[str, dict[str, Any]] = {}

    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        model = (rec.get("usage") or {}).get("model") or rec.get("model")
        if not model:
            skipped += 1
            continue
        new_key = _key(rec["system"], rec["user"], rec.get("json_mode", False), model)
        rec["key"] = new_key
        rec["model"] = model
        seen[new_key] = rec
        migrated += 1

    out = list(seen.values())
    p.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in out) + ("\n" if out else ""),
        encoding="utf-8",
    )
    return (migrated, skipped)


class RecordingLLM:
    def __init__(self, inner: LLMClient, path: Path):
        self.inner = inner
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.last_usage: dict[str, Any] = {}

    @property
    def model(self) -> str:
        return getattr(self.inner.cfg, "model", UNKNOWN_MODEL)

    def chat(self, system: str, user: str, *, json_mode: bool = False, temperature: float | None = None, max_tokens: int | None = None) -> str:
        out = self.inner.chat(
            system, user, json_mode=json_mode, temperature=temperature, max_tokens=max_tokens
        )
        self.last_usage = dict(self.inner.last_usage)
        model = self.last_usage.get("model") or self.model
        with self.path.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "key": _key(system, user, json_mode, model),
                        "model": model,
                        "system": system,
                        "user": user,
                        "json_mode": json_mode,
                        "response": out,
                        "usage": self.last_usage,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        return out

    def chat_json(self, system: str, user: str, *, temperature: float | None = None, retries: int = 1) -> dict[str, Any]:
        """与 LLMClient.chat_json 保持完全一致的重试路径（含预算放大），
        这样录制下来的每一条都能在回放时原样命中。"""
        last_err: Exception | None = None
        prompt = user
        budget = getattr(self.inner.cfg, "max_tokens", 6000)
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


class ReplayLLM:
    def __init__(self, path: Path, model: str | None = None):
        """model 必填（除历史兼容外）。

        不传的话会用缓存里出现最多的模型——只在读取旧文件时兜底，
        新代码请显式传入当前配置的模型名，否则可能命中别人的答案。
        """
        self.cache: dict[str, dict[str, Any]] = {}
        self.models: set[str] = set()
        p = Path(path)
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                rec = json.loads(line)
                self.cache[rec["key"]] = rec  # 后写的覆盖先写的
                m = rec.get("model") or (rec.get("usage") or {}).get("model")
                if m:
                    self.models.add(m)

        if model is None:
            model = sorted(self.models)[0] if len(self.models) == 1 else UNKNOWN_MODEL
        self.model = model
        self.last_usage: dict[str, Any] = {}

    def chat(self, system: str, user: str, *, json_mode: bool = False, temperature: float | None = None, max_tokens: int | None = None) -> str:
        key = _key(system, user, json_mode, self.model)
        rec = self.cache.get(key)
        if rec is None:
            other = sorted(self.models - {self.model})
            hint = (
                f"；缓存里只有这些模型的记录：{', '.join(other)}"
                f"——换模型请先 `--record`（或删缓存重录）"
                if other
                else ""
            )
            raise LLMError(
                f"回放缓存未命中（模型={self.model}）。请先用 --record 录制，"
                f"或删除缓存后重录（换过模型/prompt 后必须重录）{hint}。"
            )
        self.last_usage = dict(rec.get("usage") or {})
        return rec["response"]

    def chat_json(self, system: str, user: str, *, temperature: float | None = None, retries: int = 1) -> dict[str, Any]:
        """与 LLMClient.chat_json 保持**完全一致的**重试行为。

        录制时每一轮（含被截断的那次和重试的那次）都写进了缓存，
        所以回放必须照同样的路径走一遍，否则「录制能过、回放过不了」。
        """
        last_err: Exception | None = None
        prompt = user
        budget = 6000  # 与 LLMClient 的默认 max_tokens 对齐；不影响缓存键（键只看 prompt）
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
