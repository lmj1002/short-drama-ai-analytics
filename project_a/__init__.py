"""项目 A · 运营数据 Agent 包

快速开始（在 `short-drama-ai-analytics/` 目录下执行）：

    .venv312/Scripts/python.exe -m project_a.cli "这周 ROI 怎么样？"
    .venv312/Scripts/python.exe -m project_a.eval.run_eval --limit 5
"""

from .agent.config import RuntimeConfig
from .agent.deps import Deps
from .agent.graph import build_graph, make_checkpointer
from .agent.state import AgentState, initial_state

__all__ = [
    "AgentState",
    "Deps",
    "RuntimeConfig",
    "build_graph",
    "initial_state",
    "make_checkpointer",
]
