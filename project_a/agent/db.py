"""项目 A · 数据库访问与 SQL 沙箱

两条职责分开：

1. `fetch_one` / `fetch_all` —— 只读查询工具，节点内部使用（判断数据窗口、抽样等）。
2. `run_select(sql)` —— **唯一允许执行 LLM 生成 SQL 的入口**。

沙箱第一版（对应 `01-state-and-node-design.md` §九 决策 2）用「规则 + 只读连接 +
超时 + 行数上限」，不引入 AST。规则清单见 `check_sql_safety`，每条都对应一个
真实的越权/踩坑场景，而不是形式化的白名单。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import pymysql
from pymysql.cursors import DictCursor

from .config import DBConfig

# 允许出现在生成 SQL 中的表。LLM 看不到别的表，这里再兜一层。
ALLOWED_TABLES = {
    "user",
    "drama",
    "episode",
    "watch_record",
    "exposure_click_event",
    "payment_order",
    "kb_account",
    "kb_tx",
    "unlock_popup_event",
    "ad_spend",
    "ad_revenue",
}

# 明确禁止的语句与函数
_FORBIDDEN_KEYWORDS = re.compile(
    r"\b(insert|update|delete|drop|alter|truncate|create|grant|revoke|replace|"
    r"load_file|into\s+outfile|into\s+dumpfile|sleep|benchmark)\b",
    re.IGNORECASE,
)
_COMMENT_PATTERN = re.compile(r"(--[^\n]*|#[^\n]*|/\*.*?\*/)", re.DOTALL)
_TABLE_REF = re.compile(r"\b(?:from|join)\s+`?([a-zA-Z_][a-zA-Z0-9_]*)`?", re.IGNORECASE)


@dataclass
class SQLCheck:
    ok: bool
    errors: list[dict[str, Any]] = field(default_factory=list)
    tables: list[str] = field(default_factory=list)


def check_sql_safety(sql: str) -> SQLCheck:
    """静态检查：只允许单条 SELECT，且只能碰白名单里的表。

    刻意保持「宁严勿松」—— 误杀一条 SQL 由 RepairSQLNode 修复，
    放过去一条写语句则是数据事故。
    """
    errors: list[dict[str, Any]] = []
    stripped = sql.strip().rstrip(";").strip()

    if not stripped:
        return SQLCheck(False, [{"code": "empty_sql", "message": "SQL 为空"}])

    # 去掉注释后再判断，避免 "/* x */ DELETE" 这类绕过
    bare = _COMMENT_PATTERN.sub(" ", stripped)

    if ";" in bare:
        errors.append(
            {"code": "multiple_statements", "message": "只允许单条 SQL，发现分号分隔的多条语句"}
        )

    if not re.match(r"^\s*(select|with)\b", bare, re.IGNORECASE):
        errors.append(
            {"code": "not_select", "message": "只允许 SELECT / WITH 查询", "hint": "请改写为只读查询"}
        )

    for kw in sorted(set(m.group(1).lower() for m in _FORBIDDEN_KEYWORDS.finditer(bare))):
        errors.append(
            {"code": "forbidden_keyword", "message": f"禁止使用关键字 {kw}", "hint": "该语句只允许只读查询"}
        )

    tables = [t.lower() for t in _TABLE_REF.findall(bare)]
    unknown = sorted({t for t in tables if t not in ALLOWED_TABLES})
    for t in unknown:
        errors.append(
            {
                "code": "unknown_table",
                "message": f"表 {t} 不在允许范围内",
                "hint": f"可用表：{', '.join(sorted(ALLOWED_TABLES))}",
            }
        )

    if not tables and not errors:
        errors.append({"code": "no_table", "message": "SQL 中没有识别到 FROM 子句的表"})

    return SQLCheck(ok=not errors, errors=errors, tables=sorted(set(tables)))


def _connect(cfg: DBConfig) -> pymysql.connections.Connection:
    return pymysql.connect(
        host=cfg.host,
        port=cfg.port,
        user=cfg.user,
        password=cfg.password,
        database=cfg.database,
        charset="utf8mb4",
        cursorclass=DictCursor,
        read_timeout=max(5, cfg.max_execution_ms // 1000 + 5),
        write_timeout=5,
        autocommit=False,
    )


def fetch_all(sql: str, params: tuple | None = None, cfg: DBConfig | None = None) -> list[dict[str, Any]]:
    cfg = cfg or DBConfig()
    conn = _connect(cfg)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params or ())
            return list(cur.fetchall())
    finally:
        conn.close()


def fetch_one(sql: str, params: tuple | None = None, cfg: DBConfig | None = None) -> dict[str, Any] | None:
    rows = fetch_all(sql, params, cfg)
    return rows[0] if rows else None


@dataclass
class ExecResult:
    ok: bool
    rows: list[dict[str, Any]] = field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    elapsed_ms: int = 0
    error: dict[str, Any] | None = None


def run_select(sql: str, cfg: DBConfig | None = None) -> ExecResult:
    """在只读事务里执行一条已通过静态检查的 SELECT。"""
    import time

    cfg = cfg or DBConfig()
    started = time.time()

    check = check_sql_safety(sql)
    if not check.ok:
        return ExecResult(ok=False, error={"code": "unsafe_sql", "details": check.errors})

    conn = _connect(cfg)
    try:
        with conn.cursor() as cur:
            # MySQL 5.7.14+ 支持；低版本会报错，忽略即可（read_timeout 仍然兜底）
            try:
                cur.execute("SET SESSION MAX_EXECUTION_TIME=%s", (cfg.max_execution_ms,))
            except Exception:
                pass
            # 只读事务：即使规则漏判了写语句，MySQL 也会拒绝
            cur.execute("START TRANSACTION READ ONLY")
            cur.execute(sql)
            rows = list(cur.fetchmany(cfg.max_rows + 1))
            truncated = len(rows) > cfg.max_rows
            rows = rows[: cfg.max_rows]
            conn.rollback()
    except pymysql.err.ProgrammingError as e:
        code = e.args[0] if e.args else 0
        return ExecResult(
            ok=False,
            elapsed_ms=int((time.time() - started) * 1000),
            error={
                "code": "sql_syntax_error" if code == 1064 else "sql_semantic_error",
                "mysql_code": code,
                "message": str(e.args[1]) if len(e.args) > 1 else str(e),
            },
        )
    except pymysql.err.MySQLError as e:
        code = e.args[0] if e.args else 0
        # 可修复的 MySQL 错误码：语法、字段、表名、GROUP BY 用法
        # 1221 = CUBE/ROLLUP 与 ORDER BY 冲突 —— 换模型后真实出现过
        #（deepseek-v4.1 会写 WITH ROLLUP，而 v4-flash 不会）
        repairable = code in {1054, 1064, 1146, 1055, 3065, 3029, 1221, 1111, 1241}
        return ExecResult(
            ok=False,
            elapsed_ms=int((time.time() - started) * 1000),
            error={
                "code": "sql_execution_error" if not repairable else "sql_repairable_error",
                "mysql_code": code,
                "message": str(e.args[1]) if len(e.args) > 1 else str(e),
            },
        )
    finally:
        conn.close()

    return ExecResult(
        ok=True,
        rows=rows,
        row_count=len(rows),
        truncated=truncated,
        elapsed_ms=int((time.time() - started) * 1000),
    )
