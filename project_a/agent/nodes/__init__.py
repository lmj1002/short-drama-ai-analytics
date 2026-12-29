"""项目 A · Agent 节点包

每个节点一个文件，契约见 `01-state-and-node-design.md` §七。
所有节点都是 `(state, deps) -> dict` 的纯函数式写法，`deps` 由 graph 通过闭包注入，
这样单测里可以直接传假的 LLM / DB，不需要起图。
"""

from .analysis_output import analysis_output_node
from .calc import calc_node
from .clarify import clarify_node
from .error_output import error_output_node
from .execute_sql import execute_sql_node
from .generate_sql import generate_sql_node
from .parse_intent import parse_intent_node
from .repair_sql import repair_sql_node
from .validate_request import validate_request_node
from .validate_sql import validate_sql_node

__all__ = [
    "analysis_output_node",
    "calc_node",
    "clarify_node",
    "error_output_node",
    "execute_sql_node",
    "generate_sql_node",
    "parse_intent_node",
    "repair_sql_node",
    "validate_request_node",
    "validate_sql_node",
]
