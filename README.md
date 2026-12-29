# short-drama-ai-analytics

海外短剧运营数据分析 Agent：把运营人员的自然语言问题（ROI、充值、留存、弹框转化…）变成受控 SQL、确定性指标计算和可追溯的回答。核心是一个 **LangGraph StateGraph**，外面套一层 **Go API Gateway**（鉴权 / 限流 / 审计 / SSE / 内嵌前端工作台）。

> 数据说明：全部为脱敏后重新合成的 mock 数据（schema 与问题样本来自真实业务口径），`project_a/eval/reports/` 的评测报告基于本地 mock 库真实跑出；仓库不含任何线上数据、内网地址或密钥。

## 架构

```
Web 工作台（Gateway 内嵌，http://127.0.0.1:8080/）
   ↓
Go API Gateway :8080        X-API-Key 鉴权 / 令牌桶限流 / 审计日志 / SSE / Prometheus
   ↓
Python Agent Service :8001  FastAPI + LangGraph checkpointer
   ↓
MySQL mock_shortdrama       业务表 + 数仓表（本地 mock 库）
```

Agent 主链路（`project_a/agent/graph.py`）：

```
ParseIntent → ValidateRequest → (Clarify) → GenerateSQL → ValidateSQL
           → (RepairSQL) → ExecuteSQL → Calc → AnalysisOutput
```

## 关键设计

| 主题 | 实现 |
|---|---|
| 受控指标口径 | `project_a/agent/metric_registry.py`：公式与口径是常量；LLM 只负责把「运营黑话」映射成 `metric_key` |
| 典型口径陷阱 | ROI 必须按渠道分组、自然流量 ROI 输出 `NULL`；弹框转化率分母是 `open` 而不是 `stay_3s` |
| 时间不交给模型 | `time_utils.py` 确定性解析「这周 / 上周 / 昨天」；锚定日取数据最后一个完整日；禁止 `CURDATE()/NOW()` |
| SQL 安全 | 只读事务 + 静态表白名单 + 超时 + 行数上限；ValidateSQL 校验安全 / 日期 / 业务一致性 |
| 多轮澄清 | ClarifyNode `interrupt()` + checkpointer；`/resume` 续跑同一 thread |
| 多模型适配 | `models.py` 能力画像（JSON mode / reasoning / 输出上限），换模型只加一条画像 |
| 评测 | 19 条金标准用例，`golden_sql` 真跑比对；录制 / 回放（`--replay` 零成本复现） |
| 可观测性 | Langfuse trace（可选，未配置自动 no-op）+ Prometheus `/metrics`（Gateway 与 Agent） |
| 网关 | 常量时间 API Key 校验、每 key 令牌桶、审计 JSON 行、SSE 帧协议、内嵌工作台 |

## 目录

```
short-drama-ai-analytics/
├── project_a/                     ★ Agent（Python 3.12 / LangGraph 1.2）
│   ├── agent/                     主图、10 个节点、指标注册表、SQL 沙箱、时间工具
│   ├── service/                   FastAPI 服务 + Prometheus 指标 + /metrics
│   ├── eval/                      金标准用例、指标、LLM 录制 / 回放、历史报告
│   ├── loadtest/                  压测 / 超时探针 / 故障注入探针 + 报告
│   ├── mock/                      mock 数据生成（默认种子 42）
│   ├── sql/                       建表 DDL + 口径校验 SQL
│   └── README.md                  快速开始、关键设计、踩坑记录
├── gateway/                       ★ Go API Gateway（标准库，零第三方依赖）
│   ├── cmd/ internal/ tests/      源码与测试（含内嵌前端工作台）
│   ├── .env.example               配置模板（复制为 .env.gateway）
│   └── README.md                  接口、SSE 帧协议、验证方式
├── GATEWAY-SSE-DESIGN.md          SSE 转发设计说明
├── requirements.txt               Python 依赖（版本锁定）
├── .env.example                   配置模板（复制为 .env）
└── .gitignore / .gitattributes
```

## 快速开始

以下命令以 Windows PowerShell 为例（仓库根目录执行）。需要：Python 3.12（可用 [uv](https://docs.astral.sh/uv/) 安装，或已装 3.12 时用 `py -3.12 -m venv`）、Docker Desktop（MySQL 5.7）、Go 1.22+（仅 Gateway）。

```powershell
# 0. 配置
Copy-Item .env.example .env
Copy-Item gateway\.env.example gateway\.env.gateway
# 编辑 .env：LLM_BASE_URL / LLM_API_KEY 必填（OpenAI 兼容接口），MYSQL_* 按本地库填
# 编辑 gateway\.env.gateway：GATEWAY_API_KEYS 必填

# 1. Python 3.12 环境
uv venv --python 3.12 --seed .venv312
.venv312\Scripts\pip.exe install -r requirements.txt

# 2. MySQL 5.7（容器名 mysql57，库 mock_shortdrama）
docker run -d --name mysql57 -e MYSQL_ROOT_PASSWORD=root123 -p 3306:3306 mysql:5.7
# 生成 mock 数据并灌库（会 DROP 重建 mock_shortdrama 库）
.venv312\Scripts\python.exe project_a\mock\gen_mock_data.py

# 3. 命令行提问
.venv312\Scripts\python.exe -m project_a.cli "这周投放 ROI 怎么样？"
.venv312\Scripts\python.exe -m project_a.cli --mermaid
.venv312\Scripts\python.exe -m project_a.cli --json "今天解锁弹框的转化率怎么样？"

# 4. 回放评测（不需要 LLM）
.venv312\Scripts\python.exe -m project_a.eval.run_eval --replay

# 5. 起服务
.venv312\Scripts\python.exe -m project_a.service --port 8001
# 另开一个 PowerShell 起 Gateway
cd gateway
go build -o bin\gateway.exe .\cmd\server
.\bin\gateway.exe
# 浏览器打开 http://127.0.0.1:8080/ ，工作台「连接设置」里填 GATEWAY_API_KEYS 的任意一个
```

可选：Redis 仅在 `CHECKPOINTER=redis` 时需要；Langfuse 追踪不启动也能跑（自动降级 no-op）。

## 评测结果

（来自 `project_a/eval/reports/` 最新记录，回放模式，19 条用例）

| 指标 | 数值 | 说明 |
|---|---|---|
| `n_cases` | 19 | 覆盖 ROI / 新增 / 充值 / 弹框 / 榜单 / 留存 / 完播 / 地区 / 渠道 / 安全拒绝 / 开放问题 |
| `sql_execution_accuracy` | 1.00 | 生成的 SQL 全部可执行（安全用例不计入分母） |
| `result_accuracy` | 1.00 | 数值与金标准 SQL 一致（相对误差 2%） |
| `clarification_accuracy` | 1.00 | 双向：该问的问了、不该问的没问 |
| `hallucination_rate` | 0.00 | 答案里的数字均可溯源 |
| `avg_latency` | 163 ms | 回放模式；真实模型调用约 8~40 s |

```powershell
.venv312\Scripts\python.exe -m project_a.eval.run_eval --replay
```

## 测试

```powershell
# Go（Gateway，要求 Go 1.22+）
cd gateway
go build ./...
go vet ./...
go test ./...
node --test internal/webui/assets/core.test.mjs   # 前端纯函数 / 接口契约测试（可选）

# 浏览器冒烟测试（可选，需要 playwright-core 与系统 Chrome）
npm i playwright-core --prefix "$env:TEMP\pw"
$env:PLAYWRIGHT_MODULE = "$env:TEMP\pw\node_modules\playwright-core"
$env:CHROME_PATH = "C:\Program Files\Google\Chrome\Application\chrome.exe"
node tests\browser-smoke.cjs
```

## 文档

| 文档 | 内容 |
|---|---|
| `project_a/README.md` | Agent 快速开始、架构、关键设计、踩坑记录 |
| `gateway/README.md` | 接口、SSE 帧协议、安全与治理、验证方式 |
| `GATEWAY-SSE-DESIGN.md` | SSE 转发设计说明 |
| `project_a/eval/README.md` | 三种评测模式、六个指标、加用例、Langfuse 用法 |
| `project_a/service/README.md` | FastAPI 服务、Prometheus 指标、trace 跨进程 |
| `project_a/loadtest/README.md` | 压测方法与实测结论 |
| `project_a/loadtest/TIMEOUT-SEMANTICS.md` | 超时预算 / 断线 / 取消语义 |
| `project_a/loadtest/FAULT-INJECTION.md` | 故障注入 / 幂等 / 恢复对照 |

## 已知限制

- 数据是 mock（默认种子 42），延迟与指标不代表真实线上；评测报告的数值只在对应 mock 数据下成立。
- checkpointer 默认是本地 sqlite（单机）；多副本需换 Postgres 等共享存储并加租约。
- Agent 的并发槽位是进程内的（`MAX_CONCURRENT_RUNS=4`），多副本时全局上限会放大。
- 数据库当前用本地 root 账号；生产化前需换只读账号。
- MySQL ↔ Hologres 双源路由、K8s 部署未做。
- 造数脚本会 `DROP` 并重建 `mock_shortdrama` 库，只用于本地 mock 环境。
