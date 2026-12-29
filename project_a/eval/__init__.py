"""项目 A · Eval 包"""

from .cases import CASES, by_id
from .metrics import CaseScore, render_markdown, summarize
from .replay import RecordingLLM, ReplayLLM

__all__ = ["CASES", "CaseScore", "RecordingLLM", "ReplayLLM", "by_id", "render_markdown", "summarize"]
