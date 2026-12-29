"""项目 A · 模型能力画像

为什么要单独一张表：
不同模型的差异**不在于 prompt 要改，而在于能力声明不同**——
有没有 JSON mode、是不是推理型（吃 reasoning token）、上下文多大、单次最多能吐多少。

把这些声明集中在一个文件里，`llm.py` 的适配逻辑就能按 profile 分支，
而不是散落在 4 个 prompt 的 `if model == "xxx"` 里。

新增模型时只需要在 `MODEL_REGISTRY` 加一条；没登记的走 `DEFAULT_PROFILE`
（保守假设：不支持 JSON mode、不是推理型），跑起来会慢一点但不会崩。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelProfile:
    """一个模型的能力声明。字段都是**保守值**——宁可低估也不要高估。

    - `supports_json_mode`：能否用 `response_format={"type":"json_object"}`。
      不支持时降级为「prompt 里强调 + 正则去围栏」。
    - `is_reasoning`：是否会把 `max_tokens` 预算花在 reasoning token 上。
      推理型在预算偏小时会返回空 content，需要预放大预算。
    - `max_output_tokens`：单次输出上限。设超了网关会报错。
    - `context_window`：上下文窗口。schema prompt 塞不下时要裁剪。
    - `prefers`：模型风格偏好（用于 prompt 覆盖层的键）。
    """

    name: str
    family: str = "generic"
    supports_json_mode: bool = False
    is_reasoning: bool = False
    max_output_tokens: int = 4096
    context_window: int = 32768
    prefers: str = "generic"

    @property
    def reasoning_budget_multiplier(self) -> float:
        """推理型模型的预算放大系数。

        reasoning token 会先吃掉预算，所以真正给 content 的预算要放大。
        非推理型返回 1.0（不放大）。
        """
        return 2.5 if self.is_reasoning else 1.0


# 默认画像：遇到没登记的模型用它。保守但不激进。
DEFAULT_PROFILE = ModelProfile(name="<default>")

MODEL_REGISTRY: dict[str, ModelProfile] = {
    # ---- 实际在用的 ----
    # 注意：网关的 `deepseek-flash` 是个**别名**，响应里回的是 `deepseek-v4.1-flash-1214`。
    # 我们记录的是**请求时用的名字**（cfg.model），不是响应里的名字——
    # 否则网关一改指向，所有缓存键就全变了。
    "deepseek-flash": ModelProfile(
        name="deepseek-flash",
        family="deepseek",
        supports_json_mode=True,
        is_reasoning=True,
        max_output_tokens=8192,
        context_window=131072,
        prefers="deepseek",
    ),
    "deepseek-v4.1-flash-1214": ModelProfile(
        name="deepseek-v4.1-flash-1214",
        family="deepseek",
        supports_json_mode=True,
        is_reasoning=True,
        max_output_tokens=8192,
        context_window=131072,
        prefers="deepseek",
    ),
    # 2026-12 已下线，保留画像便于读历史缓存
    "deepseek-v4-flash": ModelProfile(
        name="deepseek-v4-flash",
        family="deepseek",
        supports_json_mode=True,
        is_reasoning=True,
        max_output_tokens=8192,
        context_window=131072,
        prefers="deepseek",
    ),
    "deepseek-v4-pro": ModelProfile(
        name="deepseek-v4-pro",
        family="deepseek",
        supports_json_mode=True,
        is_reasoning=True,
        max_output_tokens=8192,
        context_window=131072,
        prefers="deepseek",
    ),
    # ---- 网关里可切换的备选 ----
    "glm-5.3-flash": ModelProfile(
        name="glm-5.3-flash",
        family="glm",
        supports_json_mode=True,
        is_reasoning=False,
        max_output_tokens=8192,
        context_window=131072,
    ),
    "glm-5.3": ModelProfile(
        name="glm-5.3",
        family="glm",
        supports_json_mode=True,
        is_reasoning=False,
        max_output_tokens=8192,
        context_window=131072,
    ),
    "kimi-k3": ModelProfile(
        name="kimi-k3",
        family="kimi",
        supports_json_mode=True,
        is_reasoning=False,
        max_output_tokens=8192,
        context_window=131072,
    ),
    "qwen3.8-max": ModelProfile(
        name="qwen3.8-max",
        family="qwen",
        supports_json_mode=True,
        is_reasoning=False,
        max_output_tokens=8192,
        context_window=131072,
    ),
    "gpt-auto": ModelProfile(
        name="gpt-auto",
        family="openai",
        supports_json_mode=True,
        is_reasoning=False,
        max_output_tokens=4096,
        context_window=131072,
    ),
    "claude-auto": ModelProfile(
        name="claude-auto",
        family="anthropic",
        supports_json_mode=False,  # Anthropic 走的是 content blocks，没有 response_format
        is_reasoning=False,
        max_output_tokens=8192,
        context_window=200000,
        prefers="anthropic",
    ),
}


def get_profile(model: str) -> ModelProfile:
    """按模型名取画像。

    支持两种匹配：
      1. 精确匹配（`deepseek-v4-flash`）
      2. 前缀匹配（`deepseek-v4-flash-2026xxxx` → `deepseek-v4-flash`）
    没匹配到返回 DEFAULT_PROFILE，并在 profile.name 里保留原始模型名便于日志。
    """
    if model in MODEL_REGISTRY:
        return MODEL_REGISTRY[model]

    # 前缀匹配：按长度降序，避免 "glm-5.3" 抢了 "glm-5.3-flash" 的匹配
    for key in sorted(MODEL_REGISTRY, key=len, reverse=True):
        if model.startswith(key):
            base = MODEL_REGISTRY[key]
            return ModelProfile(
                name=model,
                family=base.family,
                supports_json_mode=base.supports_json_mode,
                is_reasoning=base.is_reasoning,
                max_output_tokens=base.max_output_tokens,
                context_window=base.context_window,
                prefers=base.prefers,
            )

    return ModelProfile(name=model)


def clamp_output_tokens(requested: int, profile: ModelProfile) -> int:
    """把请求的 max_tokens 夹到模型上限内。

    注意：**不要**在非推理模型上放大预算——那只会让它话更多，
    不会更准。放大只对推理模型有意义（见 `reasoning_budget_multiplier`）。
    """
    return max(256, min(int(requested), profile.max_output_tokens))


def describe_all() -> list[dict[str, object]]:
    """给 CLI / 文档用的模型清单。"""
    rows = []
    for key, p in sorted(MODEL_REGISTRY.items()):
        rows.append(
            {
                "model": key,
                "family": p.family,
                "json_mode": p.supports_json_mode,
                "reasoning": p.is_reasoning,
                "max_out": p.max_output_tokens,
                "context": p.context_window,
            }
        )
    return rows
