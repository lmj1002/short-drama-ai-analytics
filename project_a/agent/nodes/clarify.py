"""ClarifyNode —— 澄清（中断等待用户回答）

LangGraph 1.x 用 `interrupt()` 暂停图，`Command(resume=...)` 恢复。

三条纪律（§7.3）：
1. **只负责问，不负责解析答案** —— 用户回答写回 State 后回到 ParseIntentNode 重新解析。
2. **问题最少、选项明确** —— 有候选项时必须给选项，让用户点选而不是打字。
3. **轮次有限** —— `clarification_round` 在 ValidateRequest 里与上限比较，这里只递增。
"""

from __future__ import annotations

from typing import Any

from langgraph.types import interrupt

from ..deps import trace
from ..state import AgentState

# 选项上限。指标澄清需要把注册表里的 key 全部列出（当前 10 个），
# 截断到 6 会让「ctr」这类靠后的指标永远选不到 —— 用户想选的选项不存在；
MAX_OPTIONS = 12


def _compose_question(unresolved: list[dict[str, Any]]) -> tuple[str, list[str]]:
    """把多条未解决项压成「一个问题 + 一组选项」。

    空列表时给兜底文案而不是抛 IndexError —— 路由层已经保证不该进这里，
    但节点自身不该依赖调用方的正确性（防御性编程，崩在这里会污染整个 thread）。
    """
    if not unresolved:
        return ("这个问题还需要补充信息，能再说具体一点吗？", [])
    first = unresolved[0]
    extra = len(unresolved) - 1
    question = first.get("reason") or "需要补充信息"
    if extra > 0:
        question += f"（另有 {extra} 项待确认，先回答这一项）"
    options = [str(o) for o in (first.get("options") or [])][:MAX_OPTIONS]
    return question, options


def clarify_node():
    def node(state: AgentState) -> dict[str, Any]:
        unresolved = list(state.get("unresolved_items") or [])
        question, options = _compose_question(unresolved)

        # 中断点：图在此暂停，等待调用方用 Command(resume="用户回答") 恢复。
        # interrupt() 的返回值就是恢复时传入的内容；节点据此写回 State。
        answer = interrupt(
            {
                "type": "clarification",
                "question": question,
                "options": options,
                "round": state.get("clarification_round", 0) + 1,
            }
        )

        if isinstance(answer, dict):
            answer_text = str(answer.get("answer", "")).strip()
        else:
            answer_text = str(answer or "").strip()

        round_no = state.get("clarification_round", 0) + 1

        return {
            "clarification_question": question,
            "clarification_options": options,
            "clarification_answer": answer_text,
            "awaiting_clarification": False,
            "clarification_round": round_no,
            "clarification_history": [
                {"round": round_no, "question": question, "options": options, "answer": answer_text}
            ],
            "unresolved_items": [],
            "node_trace": [trace("ClarifyNode", round=round_no, answered=bool(answer_text))],
        }

    return node
