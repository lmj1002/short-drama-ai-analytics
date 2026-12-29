# 项目 A · 海外短剧运营数据 Agent

> 业务口径：投放 ROI、充值、留存、弹框转化等运营指标，全部定义在 `agent/metric_registry.py`、`agent/schema_meta.py`、`agent/time_utils.py`。
> **数据为脱敏后重新合成的 mock 数据**，schema 与问题样本基于业务经验构建；`eval/reports/` 的评测报告基于本地 mock 库真实跑出，不含任何线上数据。

## 快速开始

```powershell
# 0. 在仓库根目录：准备配置与 Windows 上的 Python 3.12 环境
Copy-Item .env.example .env            # 填 LLM_BASE_URL / LLM_API_KEY / MYSQL_PASSWORD 等
uv venv --python 3.12 --seed .venv312
.venv312\Scripts\pip.exe install -r requirements.txt

# 1. 起依赖（MySQL 里已有 mock_shortdrama 库；本机 docker 容器 mysql57，Docker Desktop 需在运行）
docker start mysql57 redis50

# 2. 提问
.venv312\Scripts\python.exe -m project_a.cli "这周投放 ROI 怎么样？"
.venv312\Scripts\python.exe -m project_a.cli "今天解锁弹框的转化率怎么样？"

# 3. 看图的执行轨迹
.venv312\Scripts\python.exe -m project_a.cli --mermaid

# 4. 跑评测（回放模式，不花钱、可复现）
.venv312\Scripts\python.exe -m project_a.eval.run_eval --replay
```

> ⚠️ Agent 必须用 Python ≥3.10（Python 3.12）。`.venv312` 需在 Windows 上重建：
> `uv venv --python 3.12 --seed .venv312`（本机已装 uv 自带 CPython 3.12；已注册 3.12 可用 `py -3.12 -m venv`）。
> 依赖版本见仓库根目录 `requirements.txt`（取自原已验证环境锁定），造数脚本所需 `pymysql` 也在其中。

## 当前评测结果

| 指标 | 数值 | 说明 |
|---|---|---|
| n_cases | **19** | ROI / 新增 / 充值 / 弹框 / 榜单 / 剧留存 / 完播率 / 地区 / 渠道 / 付费率 / 单日 / 跨周 / 安全拒绝 / 开放问题 |
| sql_execution_accuracy | **1.00** | 生成的 SQL 全部可执行（安全用例排除在分母外） |
| result_accuracy | **1.00** | 数值与金标准 SQL 一致（相对误差 2%） |
| clarification_accuracy | **1.00** | 该问的问了、不该问的没问（两个方向都测） |
| hallucination_rate | **0.00** | 答案里的数字均可溯源 |
| avg_latency | 163 ms | 回放模式；真实调用约 8~37 s |
| 当前模型 | `deepseek-flash` | 旧 `deepseek-v4-flash` 已于 2026-12 下线 |

报告在 `eval/reports/`，每份带模式、锚点、模型，可追溯。

## 架构

```
Web UI（gateway 内嵌工作台，打开 Gateway 根路径）
   ↓
Go API Gateway（鉴权 / 限流 / 审计 / SSE + 内嵌前端工作台）
   ↓
Python Agent Service（LangGraph）
   ├─ ParseIntent      意图 → 指标 key / 维度 / 时间窗口
   ├─ ValidateRequest  确定性校验：剧名→id、地区别名、榜单排序歧义、时间越界、越权意图
   ├─ Clarify          interrupt() 中断，支持多轮澄清
   ├─ GenerateSQL      口径来自受控注册表，只翻译不改写
   ├─ ValidateSQL      安全 / 日期 / 业务一致性三条线
   ├─ RepairSQL        结构化错误回灌，有次数上限
   ├─ ExecuteSQL       只读事务 + 静态白名单 + 超时 + 行数上限
   ├─ Calc             确定性计算，null 与 0 严格区分
   └─ AnalysisOutput   只解释不重算 + 数字溯源校验
   ↓
MySQL mock_shortdrama（业务库 + 数仓表同一实例，真实环境是 MySQL + Hologres 双源）
```

## 关键设计

### 1. 受控指标注册表，不让模型编口径

`agent/metric_registry.py` 里每个指标带 `formula_version` 与 `caliber_notes`。
LLM 只负责把「运营黑话」映射到 `metric_key`，公式是常量。

两个真实口径陷阱就落在这里：

- **ROI 必须按渠道分组**：老板看总盘子、投放看分渠道，一次查询同时满足；
  自然流量（`first_source IS NULL`）有充值但无消耗，ROI 无定义，必须输出 `NULL` 而不是 `0`。
- **弹框转化率分母是 `open`，不是 `stay_3s`**：`stay_3s` 是过程观察指标，
  charge 有「停留后充」和「秒充」两条**并列**路径。用 `stay_3s` 做分母等于把秒充用户
  当无效曝光，转化率虚高十几个点。

### 2. 日期不让模型算

`time_utils.py` 用确定性代码把「这周 / 上周 / 昨天」换算成具体区间，
prompt 里只给字面日期，并**禁止** SQL 出现 `CURDATE()/NOW()` ——
mock 数据是历史窗口，用函数会静默查空。

时间 preset 分两类：**单日型**（`today` / `yesterday`）返回同一天，
**区间型**（`last_3d` / `last_7d`）返回含当天的 N 天。早期把两者混在一起，
导致「昨天 ROI」把今天的数据也算了进去。

`config.py` 的细节：锚定日取「最后一个**完整**的一天」而不是 `MAX(event_dt)`，
因为 mock 生成器最后一天只有半天数据，锚错会让「今天」类查询返回几百条而非几千条，
指标全错且**不报错**。

### 2.5 多模型：能力画像 + 适配层

换模型的差异**不在 prompt 要改，而在能力声明不同**。集中在一处：

```python
# agent/models.py
@dataclass(frozen=True)
class ModelProfile:
    name, family
    supports_json_mode   # 有无 response_format
    is_reasoning         # 是否吃 reasoning token
    max_output_tokens    # 单次输出上限
    context_window
```

`llm.py` 按 profile 分支，而不是在 prompt 里写 `if model == "xxx"`：

| 差异 | 处理 |
|---|---|
| 无 JSON mode | 降级为「prompt 强调 + 正则去围栏」 |
| 推理型 | 预算 ×2.5，空返回时翻倍重试 |
| 输出上限不同 | `clamp_output_tokens` 夹到上限 |
| JSON 外面包了解释文字 | `_extract_json` 三级降级（裸 → 去围栏 → 截 `{...}`） |

**实测换模型的代价**（2026-12 网关下线 `deepseek-v4-flash` → `deepseek-flash`）：

| 项 | 结果 |
|---|---|
| prompt 改动 | **0 处** |
| 节点代码改动 | **0 处** |
| `models.py` 加一条画像 | 1 条 |
| 暴露出的真问题 | **2 个**（见下） |

两个旧模型不会触发、新模型触发的问题：

1. **`WITH ROLLUP` + `ORDER BY` 冲突**（MySQL 1221）
   v4.1 爱写 `GROUP BY x WITH ROLLUP ORDER BY y`，被归为「不可修复错误」直接走错误出口。
   修法：1221/1111/1241 加入可修复码 → 走 RepairSQL。
2. **把「投流」当成渠道名**
   模型把「投流」塞进 `dimensions.channel`，校验报「无法识别渠道」并追问用户。
   修法：`ALL_CHANNELS_TOKENS` 把这类汇总词视为「不限渠道」。

> 这两条正是「换模型必须重跑 eval」的证据——**代码没问题，是模型行为变了**。

### 3. 评测用金标准 SQL，不用 LLM 裁判

数字类问题有唯一正确答案，用 LLM-as-Judge 只会引入裁判噪声。
`eval/cases.py` 里每条用例带 `golden_sql`，运行时真跑一遍真实库得到期望值，
再与 Agent 结果按**数值**比对（别名不同不算错，百分数写法等价）。

`clarification_accuracy` 同时统计**漏澄清**和**过度澄清**——
只奖励「该问的问了」会让模型学成见问题就问。

LLM 输出录制在 `.llm_cache.jsonl`，`--replay` 可零成本复现整份报告。

## 实现过程中踩到的坑（都是真踩的）

| # | 问题 | 现象 | 修法 |
|---|---|---|---|
| 1 | prompt 里日期写死 | `data_directory` 硬编码「今天=09-17」，与传入 anchor 冲突，模型采信错的 | 改为 `data_directory(anchor)` 动态生成 |
| 2 | 锚点取 MAX(date) | 最后半天数据导致指标失真且不报错 | 取最后一个完整日 |
| 3 | 推理模型 token 被吃光 | `deepseek` 系列把预算花在 reasoning，`content` 为空且 `finish_reason=length` | 识别后自动翻倍重试 |
| 4 | 多行结果当标量 | 榜单 10 行只取第一行，「前十」变成「第一名」 | `reason=tabular_result`，整表交给输出层 |
| 5 | Decimal 不算数字 | pymysql 的 SUM 返回 Decimal，幻觉校验漏判 → 幻觉率虚高到 100% | `_collect_values` 单独处理 Decimal |
| 6 | 非查询意图进澄清 | 「帮我清空测试数据」被回问「你要看哪个指标」 | 加 `out_of_scope_request` 直达错误出口 |
| 7 | 澄清选项被截断 | `MAX_OPTIONS=6` 截掉了 `ctr`，用户想选的选项不存在 | 上限提到 12，与注册表规模对齐 |
| 8 | 剧留存少算 | 模型正确地排除了 `watch_sec=0` 脏数据（241/25），我却按未过滤的金标准（245/26）判它错 | 金标准也加 `watch_sec > 0`，并把这条写进 `caliber_notes` |
| 9 | 会员收入低估 73% | 模型只取 `vip_month`（12,338）而不是五种 vip 合计（45,639） | `revenue` 口径补「会员=vip_* 五种合计」 |
| 10 | 秒充口径按人去重 | 期望 120 个弹窗，模型给 119 个人——同一用户被弹两次 | 口径写明「以 popup_id 为单位」，并把问题措辞改成「弹窗占多少」 |
| 11 | 占比分母有真实歧义 | 模型用含 kb_buy 的分母（7.46%），金标准用不含的（8.30%） | 金标准只比对金额，占比不纳入判定（分母含不含 K币本来就该问业务方） |
| 12 | **「昨天」算成两天** | `yesterday` 返回 (anchor-1, anchor)，把今天的数据也算了进去 | 拆成单日型 / 区间型两类 preset，`yesterday` 只返回当天 |
| 13 | **维度丢了不报错** | 问「Google 和 Meta」，SQL 却查了全渠道——跑得通、看着对、答非所问 | ValidateSQL 加维度校验：解析出的 channel/region/drama 必须出现在 WHERE 里 |
| 14 | 多生成一条 previous | 用户没要环比，模型多写一条 previous 查询 | 校验后直接丢弃多余的 previous，不报错 |
| 15 | **换模型后 `WITH ROLLUP` 报错** | 新模型爱写 `GROUP BY x WITH ROLLUP ORDER BY y`（MySQL 1221），被当不可修复错误 | 1221/1111/1241 加入可修复码 |
| 16 | **换模型后把「投流」当渠道名** | 模型把「投流」塞进 `dimensions.channel`，校验追问「你想看哪个渠道」 | `ALL_CHANNELS_TOKENS` 视为不限渠道 |

## 待办

- [x] Go API Gateway（鉴权、限流、审计日志、内嵌前端；启动见 `../gateway/README.md`）
- [x] SSE 流式响应（前端工作台已用 `fetch` + `ReadableStream`，见 `../gateway/README.md`）
- [x] golden dataset 8 → 19 条（2026-11-11），覆盖 13 个业务类别
- [x] Langfuse 追踪接入（可选；`.env` 配 `LANGFUSE_*` 后启用，默认地址 http://localhost:3030）
- [ ] K8s 部署 + 只读账号（当前用 root 连库，生产必须换）
- [ ] 双数据源路由（MySQL ↔ Hologres）—— schema 元数据里已标 source，未实装

## 目录

```
project_a/
├── agent/
│   ├── config.py            配置 + 锚定日推断
│   ├── db.py                连接 + SQL 沙箱
│   ├── deps.py              依赖注入（LLM / DB 可替换）
│   ├── graph.py             主图 + 路由 + checkpointer
│   ├── llm.py               LLM 客户端 + JSON 提取 + 按 profile 适配
│   ├── models.py            ★ 模型能力画像（多模型支持）
│   ├── metric_registry.py   ★ 受控指标注册表
│   ├── schema_meta.py       ★ 表结构 + 口径注释
│   ├── state.py             AgentState（对齐 01-state-and-node-design.md）
│   ├── time_utils.py        时间窗口解析
│   └── nodes/               10 个节点
├── eval/
│   ├── cases.py             金标准用例
│   ├── metrics.py           指标定义与比对
│   ├── replay.py            LLM 录制/回放
│   ├── run_eval.py          运行器
│   └── reports/             历史报告
├── cli.py                   命令行入口
├── sql/                     DDL + 口径校验 SQL
└── mock/                    Faker 数据生成
```

## 环境与数据

| 组件 | 位置 | 说明 |
|---|---|---|
| Python venv | `.venv312` | Python 3.12 + langgraph 1.2；依赖见 `../requirements.txt`，需在 Windows 上重建 |
| MySQL 5.7.44 | docker `mysql57`，`127.0.0.1:3306` | root / root123（本地开发） |
| Redis 5.0 | docker `redis50`，`127.0.0.1:6379` | 无 RediSearch，checkpointer 用 sqlite |

```powershell
# 重新生成 + 灌库（会 DROP 重建 mock_shortdrama 库）
.venv312\Scripts\python.exe project_a\mock\gen_mock_data.py
# 校验口径（12 项）；cmd /c 保留原始字节重定向，避免 PowerShell 管道改编码
cmd /c "docker exec -i mysql57 mysql -uroot -proot123 -D mock_shortdrama -t < project_a\sql\verify.sql"
```

数据规模（默认种子 42）：50 部剧 / 3000 集 / 50,000 用户 / ~207,000 观看记录 /
~76,000 曝光点击 / ~18,300 订单 / ~63,000 K币流水 / ~51,000 弹框事件 / 360 消耗 / 120 广告收入。
