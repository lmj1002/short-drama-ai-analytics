# 项目 A · Agent State 与 Node 契约设计

> 记录日期：2026-10-26  
> 状态：第一版设计完成，待编码验证  
> 记录目的：保留本人推导过程、AI 审校修正、最终字段含义和 Node 契约，避免后续实现时只剩结论、不知道为什么这样设计。

## 一、设计边界

本项目第一版采用单 Agent + LangGraph 工作流：

```text
START
  ↓
ParseIntentNode
  ↓
ValidateRequestNode
  ├─ 信息不足 → ClarifyNode → 等待用户回答 → ParseIntentNode
  └─ 验证通过 → GenerateSQLNode
                       ↓
                  ValidateSQLNode
                    ├─ 失败 → RepairSQLNode → ValidateSQLNode
                    └─ 通过 → ExecuteSQLNode
                                 ├─ 可修复 SQL 错误 → RepairSQLNode
                                 ├─ 不可修复系统错误 → ErrorOutputNode
                                 └─ 成功 → CalcNode
                                             ↓
                                      AnalysisOutputNode
                                             ↓
                                            END
```

第一版不单独建立 `DataQualityNode`。数据质量警告由 `ExecuteSQLNode` 和 `CalcNode` 产生，最终由 `AnalysisOutputNode` 向用户说明。以后数据质量检查具备独立规则并影响流程路由时，再拆出单独节点。

## 二、本人原始设计与审校结果

### 2.1 最初的 State 映射

**本人原始设计：**

```text
query              → ParseNode
metric_names       → IntentNode
dimensions         → IntentNode
raw_data           → DataNode
metric_results     → CalcNode
insights           → AnalysisNode
final_answer       → OutputNode
```

**审校后的主要修正：**

1. `query` 拆成不可变的 `original_query` 和可被重新解析的 `normalized_query`。
2. 增加 `time_ranges`，支持“最近三天”“本周比上周”等本期与对比期。
3. `raw_data` 改为小体量的 `query_results`，避免把明细数据放入 State 和 checkpointer。
4. 增加澄清循环、SQL 验证、SQL 修复、执行错误和两个独立计数器。
5. 指标计算公式不能由 LLM 临时创造，必须从受控指标注册表读取。

### 2.2 Node 推导记录

| Node | 本人最初理解 | 审校后确定的边界 |
|---|---|---|
| `ParseIntentNode` | 输入 query，解析时间、指标名称和计算逻辑 | 只提取 `metric_keys`、维度、时间和约束；计算公式由指标注册表提供 |
| `ValidateRequestNode` | 检查指标、维度、时间是否存在，输出是或否 | 输出结构化的 `validation_errors` 和 `unresolved_items`，让澄清节点知道缺什么 |
| `ClarifyNode` | 接收验证错误，返回与验证节点相同的内容 | 直接与用户交互，生成最少且明确的澄清问题；用户回答后回到解析节点 |
| `GenerateSQLNode` | 接收无歧义的指标、时间、维度和公式，返回 SQL 或公式 | 从指标注册表读取受控公式，生成一个或多个参数化 SQL 和计算计划；不创造公式 |
| `ValidateSQLNode` | 接收 SQL 和业务条件，返回验证结果、SQL 或错误 | 只验证安全性、语法合法性和业务一致性；不修改 SQL |
| `RepairSQLNode` | 接收错误和错误 SQL，返回修复后的 SQL | 接收候选 SQL、结构化错误和原始业务意图；修复后覆盖候选 SQL，再次验证 |
| `ExecuteSQLNode` | 执行 SQL，返回成功/失败、重试次数和字段 | 只执行已验证 SQL并返回结果或结构化错误；不更新 SQL 修复次数 |
| `CalcNode` | 接收查询数据、指标和公式，返回维度及结果 | 用确定性代码按受控公式计算指标，处理对比期、除零和缺失数据，不调用 LLM |
| `AnalysisOutputNode` | 把计算结果交给大模型生成自然语言 | 仅解释已计算结果，不重算、不改数值、不虚构原因或因果关系 |

## 三、State、config 与临时变量

判断一个字段是否进入 State：

> 这个值是否由一个 Node 产生，后续 Node、条件路由或中断恢复还要使用？

| 数据类型 | 放置位置 | 本项目示例 |
|---|---|---|
| 跨 Node 的运行状态 | State | 时间范围、SQL、查询结果、错误、重试次数 |
| thread 级运行配置 | `configurable` | `thread_id`、当前用户、权限范围 |
| 静态配置 | 配置文件/常量 | `MAX_SQL_RETRIES`、表白名单 |
| 外部依赖 | 依赖注入/运行环境 | 数据库连接、Redis 客户端、LLM 客户端 |
| Node 内临时值 | Node 局部变量 | prompt 字符串、正则中间结果 |

注意：`region` 若来自用户问题，是查询维度，应进入 State；若是用户固定的数据权限范围，则属于 config。不能把它一概归入同一类。

## 四、第一版 AgentState

```python
from operator import add
from typing import Any
from typing_extensions import Annotated, TypedDict


class AgentState(TypedDict, total=False):
    # 1. 用户输入
    original_query: str
    normalized_query: str

    # 2. ParseIntentNode
    metric_keys: list[str]
    dimensions: dict[str, Any]
    time_ranges: dict[str, Any]
    query_constraints: dict[str, Any]
    unresolved_items: list[dict[str, Any]]

    # 3. ValidateRequestNode
    request_valid: bool
    validation_errors: list[dict[str, Any]]

    # 4. ClarifyNode
    clarification_question: str
    clarification_options: list[str]
    clarification_answer: str
    awaiting_clarification: bool
    clarification_round: int
    clarification_history: Annotated[list[dict[str, Any]], add]

    # 5. GenerateSQLNode
    generated_queries: list[dict[str, Any]]
    selected_tables: list[str]
    calculation_plan: list[dict[str, Any]]
    sql_generation_error: dict[str, Any] | None

    # 6. ValidateSQLNode
    sql_valid: bool
    validated_queries: list[dict[str, Any]]
    sql_validation_errors: list[dict[str, Any]]

    # 7. RepairSQLNode
    sql_retry_count: int
    sql_attempt_history: Annotated[list[dict[str, Any]], add]

    # 8. ExecuteSQLNode
    execution_succeeded: bool
    query_results: dict[str, Any]
    sql_execution_errors: list[dict[str, Any]]
    execution_metrics: dict[str, Any]

    # 9. CalcNode
    calculation_succeeded: bool
    metric_results: list[dict[str, Any]]
    calculation_errors: list[dict[str, Any]]
    data_quality_warnings: list[dict[str, Any]]

    # 10. AnalysisOutputNode
    insights: list[dict[str, Any]]
    final_answer: str
    suggested_followups: list[str]

    # 11. 终止错误
    fatal_error: dict[str, Any] | None
```

初始化只写有明确初始值的字段：

```python
initial_state: AgentState = {
    "original_query": user_query,
    "clarification_round": 0,
    "clarification_history": [],
    "sql_retry_count": 0,
    "sql_attempt_history": [],
    "data_quality_warnings": [],
}
```

### 4.1 两个计数器

| 字段 | 更新者 | 用途 | 新请求初始值 |
|---|---|---|---:|
| `clarification_round` | `ClarifyNode` | 防止与用户无限澄清 | 0 |
| `sql_retry_count` | `RepairSQLNode` | 防止 SQL 无限修复 | 0 |

计数器使用普通覆盖语义：

```python
return {
    "sql_retry_count": state.get("sql_retry_count", 0) + 1,
}
```

不需要每个 Node 返回计数器，也不需要每个 Node 手动更新 Redis。配置 checkpointer 后，LangGraph 会保存合并后的完整 State。

## 五、字段字典

### 5.1 输入、意图和请求验证

| 字段 | 生产者 | 消费者 | 更新方式 | 含义 |
|---|---|---|---|---|
| `original_query` | Gateway/调用方 | Parse、AnalysisOutput | 初始化后不改 | 用户原始问题，保留审计依据 |
| `normalized_query` | Parse | GenerateSQL、AnalysisOutput | 覆盖 | 标准化后的查询描述 |
| `metric_keys` | Parse | ValidateRequest、GenerateSQL | 覆盖 | 指标注册表中的稳定标识，如 `roi` |
| `dimensions` | Parse | ValidateRequest、GenerateSQL、Calc | 覆盖 | 地区、渠道、剧、分组等查询维度 |
| `time_ranges` | Parse | ValidateRequest、GenerateSQL、Calc | 覆盖 | 本期与可选对比期的时间范围 |
| `query_constraints` | Parse | ValidateRequest、GenerateSQL | 覆盖 | 排序、Top-N、明细/聚合等约束 |
| `unresolved_items` | Parse/ValidateRequest | Clarify | 覆盖 | 尚未确定的字段及候选选项 |
| `request_valid` | ValidateRequest | 请求路由 | 覆盖 | 解析结果是否足以生成 SQL |
| `validation_errors` | ValidateRequest | Clarify | 覆盖 | 请求层结构化错误，不是 SQL 错误 |

### 5.2 澄清循环

| 字段 | 生产者 | 消费者 | 更新方式 | 含义 |
|---|---|---|---|---|
| `clarification_question` | Clarify | UI/用户 | 覆盖 | 当前要问用户的问题 |
| `clarification_options` | Clarify | UI/用户 | 覆盖 | 降低歧义的候选项 |
| `clarification_answer` | 用户/UI | Parse | 覆盖 | 用户本轮补充回答 |
| `awaiting_clarification` | Clarify/恢复逻辑 | 流程控制 | 覆盖 | 是否正等待用户输入 |
| `clarification_round` | Clarify | 路由 | 覆盖为旧值 + 1 | 当前已澄清次数 |
| `clarification_history` | Clarify/恢复逻辑 | Parse、审计 | `Annotated[..., add]` | 历次问题与回答，只追加 |

### 5.3 SQL 生成、验证和修复

| 字段 | 生产者 | 消费者 | 更新方式 | 含义 |
|---|---|---|---|---|
| `generated_queries` | GenerateSQL/RepairSQL | ValidateSQL | 覆盖 | 当前待验证的一个或多个候选 SQL |
| `selected_tables` | GenerateSQL | ValidateSQL、审计 | 覆盖 | 本次计划访问的表 |
| `calculation_plan` | GenerateSQL | ValidateSQL、Calc | 覆盖 | 指标公式、版本、必需字段和后处理计划 |
| `sql_generation_error` | GenerateSQL | 错误路由 | 覆盖 | SQL 无法生成时的结构化错误 |
| `sql_valid` | ValidateSQL | SQL 路由 | 覆盖 | 候选 SQL 是否全部通过验证 |
| `validated_queries` | ValidateSQL | ExecuteSQL | 覆盖 | 已验证通过、允许执行的 SQL |
| `sql_validation_errors` | ValidateSQL | RepairSQL | 覆盖 | 安全、语法或业务一致性错误 |
| `sql_retry_count` | RepairSQL | 修复路由 | 覆盖为旧值 + 1 | SQL 已修复次数 |
| `sql_attempt_history` | RepairSQL | 审计、调试 | `Annotated[..., add]` | 每轮 SQL、错误和修复动作，只追加 |

### 5.4 执行、计算和输出

| 字段 | 生产者 | 消费者 | 更新方式 | 含义 |
|---|---|---|---|---|
| `execution_succeeded` | ExecuteSQL | 执行路由 | 覆盖 | 所有必要查询是否成功 |
| `query_results` | ExecuteSQL | Calc | 覆盖 | 按查询名组织的小体量聚合结果 |
| `sql_execution_errors` | ExecuteSQL | RepairSQL/ErrorOutput | 覆盖 | 数据库返回的结构化执行错误 |
| `execution_metrics` | ExecuteSQL | 监控/审计 | 覆盖 | 行数、耗时等执行信息 |
| `calculation_succeeded` | Calc | 计算路由 | 覆盖 | 指标是否成功计算 |
| `metric_results` | Calc | AnalysisOutput | 覆盖 | 按指标和维度组织的确定性结果 |
| `calculation_errors` | Calc | ErrorOutput | 覆盖 | 字段缺失、公式无法计算等错误 |
| `data_quality_warnings` | ExecuteSQL/Calc | AnalysisOutput | 第一版覆盖或集中合并 | 数据可用但存在完整性、样本量等限制 |
| `insights` | AnalysisOutput | UI | 覆盖 | 基于结果生成的结构化洞察 |
| `final_answer` | AnalysisOutput | UI | 覆盖 | 最终自然语言回答 |
| `suggested_followups` | AnalysisOutput | UI | 覆盖 | 用户可继续追问的方向 |
| `fatal_error` | 各错误出口 | ErrorOutput/UI | 覆盖 | 无法继续时的最终结构化错误 |

## 六、Reducer：`Annotated[..., add]`

LangGraph 默认用新值覆盖旧值。给字段标注 reducer 后，LangGraph 会使用 reducer 合并当前值和 Node 返回的更新值：

```python
new_value = reducer(current_value, node_update)
```

列表历史使用：

```python
clarification_history: Annotated[list[dict[str, Any]], add]
```

等价于：

```python
new_history = old_history + node_returned_items
```

因此 Node 只返回本轮新增记录：

```python
return {
    "clarification_history": [
        {
            "question": question,
            "answer": answer,
        }
    ]
}
```

不能返回“旧历史 + 新记录”，否则 reducer 会把旧历史再追加一次，产生重复。

适合追加的字段：

- `clarification_history`
- `sql_attempt_history`

不适合追加的字段：

- `generated_queries`：修复后的 SQL 应覆盖旧候选 SQL
- `validation_errors`：应反映当前验证结果
- `query_results`、`metric_results`：应反映当前有效结果
- `final_answer`：只保留当前回答

`data_quality_warnings` 可能由多个节点产生且可能重复。第一版可由 Calc 统一汇总；后续若多个节点直接追加，应改用按 `code + query_name` 去重的自定义 reducer，而不是简单 `add`。

## 七、Node 最终契约

### 7.1 ParseIntentNode

- 输入：`original_query`、`clarification_answer`、`clarification_history`
- 输出：`normalized_query`、`metric_keys`、`dimensions`、`time_ranges`、`query_constraints`、`unresolved_items`
- 约束：只识别指标标识，不生成指标公式。

### 7.2 ValidateRequestNode

- 输入：指标、维度、时间、查询约束和未解决项
- 输出：`request_valid`、`validation_errors`、`unresolved_items`
- 约束：根据指标注册表和查询类型校验；维度不是一律必填。

### 7.3 ClarifyNode

- 输入：`validation_errors`、`unresolved_items`、澄清历史和轮次
- 输出：澄清问题、候选项、等待状态和澄清轮次
- 约束：负责提问，不负责解析答案；恢复后回到 Parse。

### 7.4 GenerateSQLNode

- 输入：已验证的指标、维度、时间和查询约束，以及 Schema 元数据
- 输出：`generated_queries`、`selected_tables`、`calculation_plan`、`sql_generation_error`
- 约束：公式来自受控指标注册表；允许为本期和对比期生成多个参数化查询。

### 7.5 ValidateSQLNode

- 输入：候选 SQL、计算计划、维度、时间和约束
- 输出：`sql_valid`、`validated_queries`、`sql_validation_errors`
- 约束：检查只读安全、表字段合法、参数完整和业务一致性；不修改 SQL。

### 7.6 RepairSQLNode

- 输入：候选 SQL、验证/执行错误、计算计划、原始查询意图、Schema 和重试次数
- 输出：覆盖后的 `generated_queries`、增加后的 `sql_retry_count`、新增的 `sql_attempt_history`
- 约束：只修 SQL，不改变指标口径；超过最大次数进入错误出口。

### 7.7 ExecuteSQLNode

- 输入：`validated_queries` 及参数；数据库连接通过运行环境注入
- 输出：执行状态、查询结果、执行错误和执行指标
- 约束：使用只读连接、超时和行数限制；不修 SQL、不计算指标、不增加 SQL 修复次数。

### 7.8 CalcNode

- 输入：`query_results`、`calculation_plan`、指标、维度和时间范围
- 输出：计算状态、指标结果、计算错误和数据质量警告
- 约束：使用确定性代码计算，不调用 LLM；`null` 与 `0` 必须区分。

### 7.9 AnalysisOutputNode

- 输入：原始问题、指标结果、指标名称/单位/公式版本、维度、时间和质量警告
- 输出：`insights`、`final_answer`、`suggested_followups`
- 约束：只解释已有结果，不重算、不改数值、不虚构原因、不把相关性写成因果关系。

### 7.10 ErrorOutputNode

- 输入：当前阶段的不可恢复错误
- 输出：`fatal_error` 和面向用户的错误说明
- 约束：不泄漏数据库结构、SQL 敏感信息或内部异常堆栈。

## 八、指标注册表

指标“枚举”实际是一份受控指标注册表：

```python
METRIC_REGISTRY = {
    "roi": {
        "metric_name": "投放 ROI",
        "formula_id": "roi",
        "formula_version": "1.0",
        "formula": "(payment_amount + ad_revenue) / ad_spend",
        "required_fields": [
            "payment_amount",
            "ad_revenue",
            "ad_spend",
        ],
        "required_tables": [
            "payment_order",
            "ad_revenue",
            "ad_spend",
        ],
        "unit": "ratio",
    }
}
```

`formula_id` 长期稳定，`formula_version` 在口径发生变化时更新。它由 GenerateSQL 读取并放入 `calculation_plan`，不是由用户输入或 LLM 生成。

## 九、尚待编码验证的决策

1. ClarifyNode 使用 LangGraph `interrupt()` 后，回答写入 State 的具体方式。
2. SQL 安全检查使用 AST 解析器还是“规则 + EXPLAIN”的第一版实现。
3. 多条 SQL 是共享一个 `sql_retry_count`，还是升级为按 `query_name` 记录。
4. `data_quality_warnings` 第一版由 Calc 集中汇总，还是实现自定义去重 reducer。
5. Redis checkpointer 的具体实现和当前 Redis 版本兼容性。

