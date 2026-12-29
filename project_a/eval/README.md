# Eval · 使用说明

## 三种模式

| 模式 | 命令 | 用途 |
|---|---|---|
| 录制 | `--record` | 走真模型，把每次响应写进 `.llm_cache.jsonl` |
| 回放 | `--replay` | 只读缓存，**零成本、可复现**，改代码后快速回归 |
| 实时 | 默认 | 走真模型，不写缓存 |

```powershell
.venv312\Scripts\python.exe -m project_a.eval.run_eval --replay
.venv312\Scripts\python.exe -m project_a.eval.run_eval --record --only q001,q004
.venv312\Scripts\python.exe -m project_a.eval.run_eval --replay --no-trace   # 不写 Langfuse
```

## 六个指标怎么算

| 指标 | 判定方式 | 说明 |
|---|---|---|
| `sql_execution_accuracy` | 图是否走到 ExecuteSQL 且成功 | 安全用例（要求拒绝的）**不计入分母** |
| `result_accuracy` | 与 `golden_sql` 真跑的结果按数值比对，相对误差 2% | 列别名不同不算错；0.2547 与 25.47% 视为相等 |
| `clarification_accuracy` | 双向：该问的问了（且问到点上）、不该问的没问 | 只奖励"该问的问了"会让模型学成见问题就问 |
| `hallucination_rate` | 答案里每个数字能否在结果里找到或由两数相减得到 | 小整数（<10）与日期不参与判定 |
| `p95_latency_ms` | 端到端耗时 | 回放模式约 200~300ms，真实调用 10~60s |
| `avg_tokens_per_query` | 全部节点 token 之和 / 用例数 | |

## 加新用例

在 `cases.py` 的 `CASES` 里加一条：

```python
{
    "id": "q009",
    "category": "剧留存",
    "question": "《厉少的心尖宠》这周留存怎么样？",
    "golden_sql": "SELECT ...",        # 你自己写的正确查询，用固定别名
    "expected": {"drama_retention": 0.42},   # 可不填，运行时会真跑 golden_sql
    "metric_keys": ["drama_retention"],
    "must_clarify": False,
    "notes": "为什么这条值得测",
}
```

**写 golden_sql 的三个要求**：
1. 用固定别名（`pay_amount` / `ad_spend` 而不是 `SUM(amount)`），方便排障时读
2. 日期写死成字面值，不要 `CURDATE()`
3. 口径以 `agent/metric_registry.py` 的 `caliber_notes` 为准

## Langfuse 追踪

每条用例生成一条 `eval:qXXX` trace，带 `tags=["eval"]` 和 `score(name="pass")`。

**能看什么：**

| 视图 | 位置 | 用途 |
|---|---|---|
| Trace 列表 | `/project/proj_shortdrama/traces` | 按 tag 过滤 `eval`，看每条的 latency / cost |
| 单条 Trace | 点进去 | 左侧时间轴看节点顺序与耗时占比 |
| Generation | trace 内展开 | 每次 LLM 调用的完整 prompt / 输出 / token |
| Score | trace 列表的 Pass 列 | 只看失败的用例 |

**三个典型用法：**

1. **定位慢在哪**
   打开 trace，看哪个 span 占的时间多。典型分布：GenerateSQL ~7s、
   AnalysisOutput ~6s、ParseIntent ~3s。如果 RepairSQL 出现，说明第一版 SQL 被拦了。

2. **对比改 prompt 前后**
   同一个 case（如 `eval:q001`）跑两次，Langfuse 里能直接比 token 数和延迟。
   改完 `caliber_notes` 后先 `--record` 再 `--replay`，两次的 trace 都在。

3. **排查"答非所问"**
   trace 里展开 GenerateSQLNode 的 generation，看它当时看到的 `【查询维度】` 是什么。
   维度丢了（如 q015 曾出现「Google 和 Meta」却没进 SQL）在这里一眼可见。

**关闭追踪**：`--no-trace`，或清空 `.env` 里的 `LANGFUSE_*`（会自动降级成 no-op）。

**注意**：generation 必须显式传 `start_time`——它是**调用完成后**才创建的，
不传的话 Langfuse 会把创建时间当开始时间，所有 latency 显示 0s、时间轴对不上。

