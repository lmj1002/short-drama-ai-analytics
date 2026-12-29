"""LLM 客户端封装 + 结构化输出

网关（OpenAI 兼容接口，地址由 LLM_BASE_URL 指定）模型可换。这里只做三件事：

1. 统一从 RuntimeConfig 读配置；
2. `chat_json()` —— 要求模型返回 JSON，并做一次「解析失败 → 重试」；
3. 记录每次调用的 token 与耗时，供 eval 计算单次成本。

不做 function calling —— 本项目的工具是确定性的 SQL 执行，由图控制，
让模型自己决定调哪个工具反而削弱了可测性。

多模型兼容
----------
所有「跟这个模型打交道」的差异都收在这里，靠 `ModelProfile` 分支，
不在 prompt 里写 `if model == "xxx"`：

| 差异 | 处理 |
|---|---|
| 不支持 JSON mode | 降级为「prompt 里强调 JSON + 正则去围栏」 |
| 推理型（吃 reasoning token） | 预算 ×2.5，必要时翻倍重试 |
| 输出上限不同 | `clamp_output_tokens` 夹到模型上限 |
| 模型风格不同 | prompt 覆盖层（见各 node 的 build_user_prompt） |
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from openai import OpenAI

from .config import LLMConfig
from .models import ModelProfile, clamp_output_tokens, get_profile

_JSON_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)
# 模型有时会在 JSON 前后加解释文字。抽取第一个 { 到最后一个 }
_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)


class LLMError(RuntimeError):
    pass


def _extract_json(raw: str) -> dict[str, Any]:
    """从模型输出里抽出 JSON 对象。

    三级降级：
      1. 直接 parse（最长见）
      2. 去掉 markdown 围栏后再 parse
      3. 从第一个 { 到最后一个 } 截出来再 parse（模型在前面加了「好的，这是结果：」）
    """
    for candidate in (
        raw,
        _JSON_FENCE.sub("", raw).strip(),
    ):
        try:
            data = json.loads(candidate)
            if isinstance(data, dict):
                return data
        except Exception:  # noqa: BLE001
            pass

    m = _JSON_OBJECT.search(raw)
    if m:
        try:
            data = json.loads(m.group(0))
            if isinstance(data, dict):
                return data
        except Exception:  # noqa: BLE001
            pass

    raise ValueError("无法从输出中解析出 JSON 对象")


class LLMClient:
    def __init__(self, cfg: LLMConfig | None = None, profile: ModelProfile | None = None):
        self.cfg = cfg or LLMConfig()
        if not self.cfg.base_url:
            raise LLMError("LLM_BASE_URL 未配置：请在 .env 或环境变量里给出 OpenAI 兼容接口地址")
        self.profile = profile or get_profile(self.cfg.model)
        self._client = OpenAI(
            base_url=self.cfg.base_url,
            api_key=self.cfg.api_key,
            timeout=self.cfg.timeout_s,
        )
        self.last_usage: dict[str, Any] = {}

    # ------------------------------------------------------------------
    def _call(self, system: str, user: str, *, json_mode: bool, temperature: float | None, max_tokens: int) -> tuple[str, str]:
        """底层调用。返回 (content, finish_reason)。"""
        budget = clamp_output_tokens(max_tokens, self.profile)
        kwargs: dict[str, Any] = {}

        # 只有模型声明支持 JSON mode 才传 response_format，
        # 否则某些网关会直接 400
        if json_mode and self.profile.supports_json_mode:
            kwargs["response_format"] = {"type": "json_object"}

        started = time.time()
        resp = self._client.chat.completions.create(
            model=self.cfg.model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=self.cfg.temperature if temperature is None else temperature,
            max_tokens=budget,
            **kwargs,
        )
        elapsed = int((time.time() - started) * 1000)
        usage = getattr(resp, "usage", None)
        self.last_usage = {
            "model": self.cfg.model,
            "family": self.profile.family,
            "json_mode": bool(json_mode and self.profile.supports_json_mode),
            "prompt_tokens": getattr(usage, "prompt_tokens", 0) if usage else 0,
            "completion_tokens": getattr(usage, "completion_tokens", 0) if usage else 0,
            "latency_ms": elapsed,
        }
        choice = resp.choices[0]
        return (choice.message.content or "").strip(), str(getattr(choice, "finish_reason", "") or "")

    # ------------------------------------------------------------------
    def chat(
        self,
        system: str,
        user: str,
        *,
        json_mode: bool = False,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        budget = max_tokens or self.cfg.max_tokens
        content, finish_reason = self._call(
            system, user, json_mode=json_mode, temperature=temperature, max_tokens=budget
        )

        # 推理型模型：预算全花在 reasoning_content 上 → content 为空
        if not content and finish_reason == "length" and self.profile.is_reasoning:
            bumped = int(budget * self.profile.reasoning_budget_multiplier)
            self.last_usage["retried_with_max_tokens"] = bumped
            return self.chat(
                system, user, json_mode=json_mode, temperature=temperature, max_tokens=bumped
            )

        if not content:
            raise LLMError(f"模型返回空内容（finish_reason={finish_reason or '?'}）")
        return content

    # ------------------------------------------------------------------
    def chat_json(
        self,
        system: str,
        user: str,
        *,
        temperature: float | None = None,
        retries: int = 1,
    ) -> dict[str, Any]:
        """要求 JSON 输出，解析失败自动重试。

        重试时**同时放大约束**：相当一部分解析失败其实是输出被 max_tokens 截断
        （`Unterminated string`、JSON 提前结束），只把错误喂回去、预算不变会重蹈覆辙。
        """
        last_err: Exception | None = None
        prompt = user
        budget = self.cfg.max_tokens
        json_mode = self.profile.supports_json_mode

        for _ in range(retries + 1):
            raw = self.chat(system, prompt, json_mode=json_mode, temperature=temperature, max_tokens=budget)
            try:
                return _extract_json(raw)
            except Exception as e:  # noqa: BLE001 - 需要把失败原因喂回模型
                last_err = e
                budget = min(int(budget * 1.8), self.profile.max_output_tokens)
                prompt = (
                    f"{user}\n\n"
                    f"上一次输出无法解析为 JSON 对象（{e}）。"
                    f"只返回合法的 JSON，不要任何解释或 markdown 代码围栏。"
                    f"如果是因为内容过长被截断，请精简 SQL 的换行与缩进后重新输出。\n"
                    f"输出必须是一个 JSON 对象，以 {{ 开头、}} 结尾。"
                )
        raise LLMError(f"JSON 解析失败：{last_err}")
