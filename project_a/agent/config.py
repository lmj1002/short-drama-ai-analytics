"""项目 A · 运行配置

所有外部依赖（数据库、LLM、checkpointer）都从这里读，节点内部不直接读环境变量。

「锚定日期」说明
----------------
mock 数据的窗口是固定的（2026-08-18 ~ 2026-09-17）。如果按系统当前时间解析
「这周」「昨天」，就会查到一个空区间 —— 这是 mock 场景最容易踩的坑。

因此本项目把「今天」显式锚定到数据窗口的最后一天，启动时从库里读 MAX(event_dt)，
可用 ANCHOR_DATE 覆盖。真实环境里这个值就是系统当天日期，切换成本为零。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

# ★ .env 必须在本模块**导入时**就加载。
# 下面这些 dataclass 的默认值是在「类定义时」求值的 —— 也就是说
# `RuntimeConfig` 一旦被 import，环境变量就已经固化了。
# 在 main() 里再调 load_dotenv() 已经来不及：配置对象拿到的是空值，
# 而且不会报错，只会让追踪静默关闭。
_ROOT = Path(__file__).resolve().parents[2]
try:
    from dotenv import load_dotenv

    load_dotenv(_ROOT / ".env", override=False)
except Exception:  # noqa: BLE001 - 没装 python-dotenv 时退回系统环境变量
    pass


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class DBConfig:
    host: str = _env("MYSQL_HOST", "127.0.0.1")
    port: int = int(_env("MYSQL_PORT", "3306"))
    user: str = _env("MYSQL_USER", "root")
    password: str = _env("MYSQL_PASSWORD", "root123")
    database: str = _env("MYSQL_DB", "mock_shortdrama")
    # 单条 SQL 的最大执行时间（毫秒），MySQL 5.7.14+ 支持 MAX_EXECUTION_TIME
    max_execution_ms: int = int(_env("SQL_MAX_EXECUTION_MS", "10000"))
    # 结果集最大行数
    max_rows: int = int(_env("SQL_MAX_ROWS", "200"))


@dataclass(frozen=True)
class LLMConfig:
    # 不内置任何网关地址：必须在 .env / 环境变量里显式给出 LLM_BASE_URL
    base_url: str = _env("LLM_BASE_URL", "")
    api_key: str = _env("LLM_API_KEY", "") or _env("ANTHROPIC_API_KEY", "")
    model: str = _env("LLM_MODEL", "deepseek-flash")
    temperature: float = float(_env("LLM_TEMPERATURE", "0"))
    max_tokens: int = int(_env("LLM_MAX_TOKENS", "2000"))
    timeout_s: int = int(_env("LLM_TIMEOUT_S", "90"))


@dataclass(frozen=True)
class FlowConfig:
    max_sql_retries: int = int(_env("MAX_SQL_RETRIES", "3"))
    max_clarification_rounds: int = int(_env("MAX_CLARIFICATION_ROUNDS", "2"))
    # "" / "sqlite" -> 本地文件；"memory" -> 仅进程内；"redis" -> Redis（需要 RediSearch）
    checkpointer: str = _env("CHECKPOINTER", "sqlite")
    sqlite_path: str = _env("CHECKPOINT_SQLITE", "project_a/.checkpoints.sqlite")
    redis_url: str = _env("REDIS_URL", "redis://127.0.0.1:6379/0")


@dataclass(frozen=True)
class LangfuseConfig:
    """可选依赖：留空则追踪自动降级为 no-op（见 tracing.NullTracer）。"""

    host: str = _env("LANGFUSE_HOST", "http://localhost:3030")
    public_key: str = _env("LANGFUSE_PUBLIC_KEY", "")
    secret_key: str = _env("LANGFUSE_SECRET_KEY", "")
    flush_at: int = int(_env("LANGFUSE_FLUSH_AT", "15"))
    release: str = _env("LANGFUSE_RELEASE", "project-a-dev")


@dataclass
class RuntimeConfig:
    db: DBConfig = field(default_factory=DBConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    flow: FlowConfig = field(default_factory=FlowConfig)
    langfuse: LangfuseConfig = field(default_factory=LangfuseConfig)
    anchor_date: date = field(default_factory=lambda: date.today())

    @classmethod
    def load(cls, anchor_date: date | None = None) -> "RuntimeConfig":
        cfg = cls()
        if anchor_date is not None:
            cfg.anchor_date = anchor_date
            return cfg

        env_anchor = os.environ.get("ANCHOR_DATE")
        if env_anchor:
            cfg.anchor_date = date.fromisoformat(env_anchor)
            return cfg

        # 从库里推断：取「最后一个完整的一天」为「今天」。
        # 直接取 MAX(date) 会踩到一个真实问题——mock 生成器最后一天只写了半天数据，
        # 锚到那里会让「今天」类查询全部返回几百条而非数千条，指标失真且不报错。
        try:
            from .db import fetch_all

            rows = fetch_all(
                "SELECT DATE(event_dt) AS d, COUNT(*) AS c FROM watch_record "
                "GROUP BY d ORDER BY d DESC LIMIT 8"
            )
            for prev, cur in zip(rows, rows[1:]):
                if cur["c"] and prev["c"] >= cur["c"] * 0.5:
                    cfg.anchor_date = prev["d"]
                    break
            else:
                if rows:
                    cfg.anchor_date = rows[0]["d"]
        except Exception:  # 数据库不可用时退回系统日期，不阻断启动
            pass
        return cfg


def default_week_window(anchor: date) -> tuple[date, date]:
    """「这周」= 锚定日往前 7 天（含当日），与运营口径的滚动 7 天一致。"""
    return anchor - timedelta(days=6), anchor
