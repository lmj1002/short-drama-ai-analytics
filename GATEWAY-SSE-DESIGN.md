# SSE 转发 · 设计说明

> 写于 2026-12-15，实现并验证于 2026-12-16
> 前置阅读：`gateway/README.md`（接口与启动）
> **状态：已实现。** 轮询与 SSE 两条路径并存，`Accept` 协商。实现结果与验证见 §12。

---

## 0. 一句话

给现有的「提问 → 澄清 → 再问」轮询流程加一条**实时进度流**：
客户端能看见图走到了哪个节点，而不是干等 8~40 秒拿一个 JSON。

**语义不变**：澄清仍然是一次请求结束、下次 resume 开新请求。
SSE 只换了结果的传输方式，不改变会话模型。

---

## 1. SSE 是什么（给不熟的人）

**Server-Sent Events**：一个 HTTP 响应，响应头 `Content-Type: text/event-stream`，
服务端写进去的每一段文本都是一帧事件，客户端边收边处理。**连接不关，事件可以一直发**。

### 1.1 神经末梢：帧格式

SSE 的协议就是纯文本，规则极少：

```
event: progress
data: {"seq":3,"node":"GenerateSQLNode"}

event: final
data: {"thread_id":"http-…","status":"completed"}

: ping
```

- 每行 `字段: 值`，**空行表示一帧结束**
- `event:` 是事件名（客户端按名字注册回调），缺省为 `message`
- `data:` 是载荷，一行一拼接（多行 `data:` 会拼成一条，用 `\n` 分隔）
- 以 `:` 开头的行是**注释**，协议规定客户端忽略 —— 这就是「心跳」的标准做法
- 没有二进制、没有握手、没有帧头长度 —— 比 WebSocket 简单一个数量级

### 1.2 和另外两种方案的对比

| | 轮询（现状） | **SSE** | WebSocket |
|---|---|---|---|
| 传输方向 | 一问一答 | **服务端 → 客户端单向** | 双向 |
| 协议栈 | 普通 HTTP | **普通 HTTP**（可过任何代理） | 需升级握手，部分代理/网关要放行 |
| 断线重连 | 客户端自己决定 | 浏览器 `EventSource` 自动重连（服务端可发 `id:` + `retry:` 控制） | 自己实现 |
| 客户端能带请求体 | ✅ | ❌（GET 流无 body） | ✅ |
| 鉴权灵活性 | 任意头 | 浏览器原生 `EventSource` **不能自定义头** | 任意头 |
| 适合本项目的点 | 简单，但无中间进度 | **我们要的正是单向推送** | 过度设计：我们不需要客户端往流里写东西 |

### 1.3 一个必须知道的事实

**SSE 是单向的。** 流一旦打开，客户端只能读，不能在这个流里回答「按哪个指标？」。
用户回答必须**另发一个 HTTP 请求**（`resume`）。这不是设计缺陷，而决定了整个流程的形状
（见 §3）。

另外：`fetch()` 读 `text/event-stream` 时需要自己解析帧，但**可以带任意请求头**；
`EventSource` 会自动解析但不能带头、只能 GET。当前没有前端，这一点先记下（见 §5 决策 3）。

---

## 2. 现有轮询流程（作为对照）

```
POST /api/v1/query  {"question": "这周表现最好的十部剧是哪些？"}
  ← 200 {"status":"need_clarification", "clarification":{...}, "thread_id":"http-…"}

POST /api/v1/query/http-…/resume  {"answer":"ctr"}
  ← 200 {"status":"need_clarification", "clarification":{...}}     ← 第二问

POST /api/v1/query/http-…/resume  {"answer":"按点击率（投放效率）"}
  ← 200 {"status":"completed", "final_answer":"…", "metrics":[…]}
```

问题：每次请求都是一次**黑盒**。真实 LLM 调用 8~40 秒，期间客户端只有一个转圈。

### 2.1 图里能观察到什么

LangGraph 的 `graph.stream(..., stream_mode="updates")` 每**穿过一个节点**就产出一个 chunk：

```
chunk: {"parse_intent":      {...state 增量...}}
chunk: {"validate_request":  {...}}
chunk: {"clarify":           {...}}        ← 澄清时，节点内 interrupt，图暂停
```

用当前的图（`agent/graph.py`）：

- 简单问题：`parse_intent → validate_request → generate_sql → validate_sql → execute_sql → calc → analysis_output`，7 个 chunk
- 需要修 SQL：中间多 `repair_sql` 循环（最多 3 次）
- 需要澄清：`parse_intent → validate_request → clarify`，然后停

**这就是 SSE 相对轮询唯一新增的实际价值**：用户能看到卡在 GenerateSQL 还是 RepairSQL。

> ⚠️ 回放模式（`--replay`）整轮 150ms，这个事件基本看不到。
> 演示时要走真实调用，否则 progress 一闪而过。

---

## 3. 核心心智模型：**一条流 = 图往前走一步**

```
客户端                     Gateway                  Agent(8001)                checkpointer(sqlite)
  │
  │ POST /query ─────────► 鉴权 → 限流(扣 1 个令牌) → 开流
  │ Accept: text/event-stream        │ POST /query ────► graph.stream(updates)
  │ X-API-Key: …                     │                   │ 每个节点结束 → chunk
  │                                  │ ◄── progress ─────┤
  │ ◄════════ progress ══════════════┤ ◄── progress ─────┤
  │ ◄════════ clarification ═════════┤ ◄── __interrupt__ ┤   ← 终态 1
  │   (流关闭，这次请求结束)         │                   │
  │                                  │ 审计写一行(status=need_clarification)
  │
  │ POST /query/{tid}/resume ──► 新的一条流，同上路径，Command(resume="ctr")
  │ ◄════ progress / final ══════════┤                   │   ← 终态 2
```

三条规则：

1. **流的第一个事件永远是 `meta`**，带 `thread_id` —— 客户端靠它 resume。
2. **流的最后一个事件永远是终态**：`clarification` / `final` / `error` 三选一，然后关流。
   不存在「流挂着等用户回答」。
3. **resume 是全新的流**，与上一条流无任何连接层的关系，只靠 `thread_id` 关联。

### 3.1 为什么澄清时关流、而不是挂着等

SSE 单向，用户回答只能另发请求。若要在同一条流里等：

- Agent 侧要为每个 thread 维护「一个等待中的连接」，用户 5 分钟后才答、中途刷新页面、答到一半断线 —— 每一种都要处理；
- 还要处理「resume 请求到达时，怎么找到正在等的那条流」的会合问题；
- 并发槽位（`MAX_CONCURRENT_RUNS=4`）会被**闲置的等待**占着。

关流后这些全部不存在：gateway 无新增状态，`resume` 完全复用现有语义，
thread 状态由 sqlite checkpointer 兜着（已验证：Agent 重启后仍可 resume）。

**代价**：客户端要自己记住 `thread_id` 并在拿到 `clarification` 后发新请求。
这是澄清交互本身的要求，不是 SSE 带来的。

---

## 4. 事件契约（两端共用，先定死）

| event | data | 何时发 | 是否终态 |
|---|---|---|---|
| `meta` | `{"thread_id":"http-…","status":"running"}` | 第一帧，必发 | 否 |
| `progress` | `{"seq":1,"node":"ParseIntentNode","elapsed_ms":812}` | 每个节点结束 | 否 |
| `clarification` | `{"thread_id":"…","question":"…","options":["…"],"round":1}` | 图在 Clarify 中断 | **是** |
| `final` | 见下 | 图跑完 | **是** |
| `error` | `{"code":"…","message":"…"}` | 出错 | **是** |
| `:` 注释行 | `ping` | 15s 无事件时 | 否 |

`final` 的字段与现在的 JSON 响应**完全一致**（前端两种传输共用一份渲染逻辑）：

```json
{
  "status": "completed",
  "final_answer": "…",
  "metrics": [ … ],
  "warnings": [],
  "trace_url": "http://localhost:3030/…",
  "clarification_round": 0,
  "sql_retry_count": 0,
  "error_code": null,
  "request_id": "…"
}
```

`thread_id` 在 `meta` 里已经给过，`final` 里可以不重复（也可重复，便于客户端不依赖状态机）。

**约定**：`progress` 的 `node` 用图里的节点名（`parse_intent`）还是类名（`ParseIntentNode`）？
建议**类名**，与 `node_trace` 里的 `node` 字段一致，前端不用做映射表。

---

## 5. 关键设计决策

### 决策 1：按 `Accept` 头协商，SSE 是叠加不是替换

```
Accept: text/event-stream  → 开流
否则                       → 现有 JSON 响应（一字不改）
```

理由：现有轮询调用方和 Go 测试一行不用改；两条路径可并排验证；真有问题可以只回滚一种。

### 决策 2：鉴权/限流语义不变，扳机在「开流时」

- `X-API-Key` 校验：**开流前**，401 直接普通 JSON 错误响应（不可能开流后再报鉴权错）
- 限流：**开流时扣 1 个令牌**，整个流算 1 次请求。不按事件数扣，否则长查询天然被罚
- 审计：**流结束时写一行**，`latency_ms` = 整条流时长，`status` = 终态
  - 注意：`question` 要在开流时写进 entry，因为流式 handler 结束时手里没有 request body 了

### 决策 3：前端用 `fetch()` 而不是 `EventSource`（当前无前端，只影响未来）

`EventSource` 不能设 `X-API-Key` 头。两条路：

- **A（推荐）**：`fetch()` + `ReadableStream` 手动解 SSE。约 30 行，能带任意头
- B：`POST /stream-ticket` 换一次性 ticket，再 `EventSource("/stream?ticket=…")`

没有前端时先写 API、拿 curl 验证；真到做前端再选 A。README 里写明这条限制。

### 决策 4：要不要心跳（**待定**，见 §9）

长节点期间（GenerateSQL 一次 LLM 调用可达 90s）流上没有任何字节。
本机直连没问题；一旦经过 nginx / 公司网关 / 云 LB，常见 60s 空闲就断。
`: ping` 注释行是最便宜的解法，但 Python 侧实现要多一层线程+队列桥接（见 §6.1）。

---

## 6. 两侧实现要点

### 6.1 Python（`project_a/service/`）

新增 `runtime.submit_stream()` / `resume_stream()`，产出统一的事件序列。

**结构：async generator + 工作线程 + queue**

```
async def event_stream(...):
    q = queue.Queue()
    thread = threading.Thread(target=work, args=(q,))   # 图是同步阻塞的
    thread.start()
    while True:
        item = await asyncio.to_thread(q.get)           # 不阻塞事件循环
        if item is DONE: break
        yield render(item)
```

为什么不能纯同步生成器：Graph 是同步阻塞的，一次 LLM 调用期间生成器什么都不产出，
心跳发不出来。Starlette 的 `StreamingResponse` 支持 async 生成器，但要自己保证
不阻塞事件循环 —— 所以用线程跑图、queue 传 chunk、`asyncio.to_thread` 取。

**分帧逻辑**（`work()` 内部）：

```python
for chunk in graph.stream(state, config, stream_mode="updates"):
    if "__interrupt__" in chunk:      # 中断：发 clarification，结束
        yield_event("clarification", payload)
        return
    for node_name, _delta in chunk.items():
        yield_event("progress", {"seq": n, "node": node_name, "elapsed_ms": …})

final = graph.get_state(config).values   # 终态从快照拿，不用结果拼
yield_event("final", summarize(final))
```

注意：**`graph.stream()` 的返回值里没有完整 state**，只有增量。
终态必须 `get_state()` 再取 —— 这一点和现在的 `_run()` 一致。

**token 用量**：沿用 `UsageCountingLLM`，`final` 里带上 `usage`（内部字段），
Gateway 用它写审计后剔除，不进 `final` 给前端。

**异常**：图内异常 → `error` 事件，**不要**让连接无解释地断开。
HTTP 状态码已经 200 了，没法再改，错误只能走事件。

### 6.2 Go（`gateway/`）

**① 单独建一个流式 HTTP 客户端 —— 这是最容易踩的坑**

现有 `agentclient` 的 `Client.Timeout = 90s` 对**整个响应包括 body** 生效。
拿它发流，90 秒后必然被切断，而且报 `context deadline exceeded`，看着像上游挂了。

```go
// 流式客户端：不设总超时，只限制「连上并拿到响应头」的时间
&http.Client{Transport: &http.Transport{ResponseHeaderTimeout: 15 * time.Second}}
```

**② 逐帧解析、逐帧转发**

```go
br := bufio.NewReader(resp.Body)
for {
    event, data, err := readEvent(br)   // 读到空行成帧
    // 原样写回："event: x\ndata: y\n\n"
    w.Write(frame)
    rc.Flush()                           // ← 漏这句 = SSE 退化成普通响应
}
```

`statusWriter`（`internal/audit`）已经实现了 `Unwrap()`，所以
`http.NewResponseController(w).Flush()` 能直接拿到底层 `ResponseWriter`。

**③ 响应头**

```
Content-Type: text/event-stream; charset=utf-8
Cache-Control: no-cache
X-Accel-Buffering: no          ← 给 nginx 看：别缓冲
Connection: keep-alive
```

**④ 保底措施**

- **墙钟上限**（如 5 分钟）：到点发 `error{code:"stream_timeout"}` 再关
- **客户端断线检测**：`r.Context().Done()`。注意：断线**不会**中断正在跑的 LLM 调用
  （线程池里的阻塞调用杀不掉），只是 Gateway 不再读
- **中途错误**：上游在流中途出错 → 发 `error` 事件，不要只关连接，否则客户端分不清「跑完了」和「挂了」

---

## 7. 已知的坑（都会在这个仓库里真实出现）

| # | 坑 | 现象 | 处理 |
|---|---|---|---|
| 1 | 用现有 90s 超时的客户端发流 | 90s 后静默断流，报 `context deadline exceeded` | 单独建流式客户端（§6.2 ①） |
| 2 | 忘记 Flush | 所有事件在结束时一次性吐出 | 每帧 Flush；已有 `Unwrap()` |
| 3 | 客户端断线 | 不会中断在跑的 LLM；孤儿 run 无法 resume | 现有 probe 会返回 409，只记审计 |
| 4 | **断线发生在 `final` 之前** | 图其实跑完了，但客户端没拿到；再 resume 报 409 | 需要 §8 的对账接口，否则这是 SSE 唯一比轮询差的地方 |
| 5 | 代理缓冲 | 本机无感，上 nginx 才暴露 | `X-Accel-Buffering: no` 提前写 |
| 6 | 澄清流的审计缺 `question` | 审计在流结束时写，那时 request body 已关 | 开流时把 `question` 写进 entry |
| 7 | 回放模式进度太快 | progress 基本看不到 | 演示走真实调用；文档说明 |
| 8 | 心跳实现成本 | 加了心跳 Python 侧要多一层桥接 | 见 §9 问题 2，可先不做 |

---

## 8. 建议顺手加的：`GET /api/v1/query/{thread_id}`（**待定**，见 §9）

返回该 thread 的最后快照（`status` / `final_answer` / `metrics` / 是否在等澄清）。

用途只有一个但很实在：**SSE 断线后对账**。
轮询天然没这个问题（每次请求都现拿结果）；SSE 下客户端在 `final` 之前断线，
就处于「结果已算完、但我没收到」的状态。有了这个接口：

```
GET /api/v1/query/http-…  → {"status":"completed", "final_answer":"…", "metrics":[…]}
```

实现上复用 `runtime._probe_graph().get_state()`，约 30 行，
不新增任何状态 —— checkpointer 里本来就有。

---

## 9. 已决定（三个都做了）

| # | 问题 | 决定 | 落地 |
|---|---|---|---|
| 1 | 对账接口 `GET /query/{thread_id}` | **做** | Python `runtime.snapshot()` + Go `agentClient.Snapshot()`，30 行 |
| 2 | 心跳 `: ping` | **做** | Python 消费方按 15s 空闲产心跳（不需要额外线程） |
| 3 | 事件名 `meta / progress / clarification / final / error` | **定** | 已写进 `gateway/README.md` 契约表 |

---

## 10. 落地顺序与验证清单

1. **Python**：`runtime` 加流式方法 + 分帧；`app.py` 加 `Accept` 协商
   - 验证：`curl -N http://127.0.0.1:8001/api/v1/query -H 'Accept: text/event-stream' -d …`
   - 三个终态各跑一遍：简单问题→`final`；q005→`clarification`；「帮我清空测试数据」→`error`(failed)
2. **Go**：流式客户端 + 解析器 + 透传 handler
   - 验证：`curl -N` 经 `:8080` 看到逐帧输出；401/429 仍是普通 JSON
3. **端到端**：`curl -N` 走一轮完整澄清（提问→progress→clarification→resume→progress→final）
4. **对账接口**（若做）
5. **单测**：
   - Go：SSE 帧解析（含多行 `data:`、注释行、跨 TCP 包拆帧）
   - Go：`Accept` 协商分支；SSE 请求仍扣 1 个令牌
   - 断线时审计仍写出一行
6. **回归**：`.venv312\Scripts\python.exe -m project_a.eval.run_eval --replay --no-trace`
   —— 19 条必须仍全绿（`agent/` 不改，理应不受影响）

规模估计：Python ~150 行，Go ~200 行（含单测）。

---

## 11. 验证过 vs 未验证

**已验证**（轮询路径，上一轮）：
- 澄清两轮 + resume，Agent 重启后 thread 仍可续（sqlite checkpointer）
- 401 / 429 / `thread_not_found`(404) / `not_awaiting_clarification`(409)
- 审计日志含 token / 耗时 / 成败
- `/health` 真探 MySQL（停库后立刻 degraded）
- 19 条 eval `--replay` 全绿

**已验证**（SSE，2026-12-16 实现后，全部是实测）：
- 三个终态：简单问题→`final`；q005→`clarification`；「清空测试数据」→`final`(failed)
- 经 Gateway 的完整一轮：`meta → progress×N → clarification` → resume 新流 → `final`
- 对账：awaiting 时返回 `need_clarification`，完成后返回 `completed`+metrics，不存在→404
- `Accept` 协商：带 `text/event-stream`（含 `;q=0.9`）开流，不带走整包 JSON
- 开流前错误仍是 401/409——不会先发 200 空流
- `final`/`clarification` 帧的 `usage` 被剥离，但 token 已进审计（澄清轮 1676、完成轮 6744）
- 心跳：合成测试（静默 0.8s、间隔 0.3s）产出 2 个心跳
- 并发：两条流同一时刻（t=24.90s）都拿到 `meta`，事件真正交错——事件循环未被阻塞
- 断线：客户端 4s 断开 → 审计记 `client_disconnected`；工作线程在节点边界退出，并发槽位归还（4→4）
- 并发槽位：stop 后 drain 2.6s，信号量回到 4

**验证过（2026-12-18 补测，原「未验证」三项）**：
- **浏览器冒烟测试**：装了 `playwright-core`（放系统临时目录，不入仓库），用系统 Chrome 跑通
  `tests/browser-smoke.cjs`。全量 mock 用例 16 个请求、0 浏览器错误/CSP 违规；
  `FRAME_LIVE_CHECK=1` 真实查询也过（`sawProgressNodes:true`、`metricTile:25.47%`）。
  覆盖：多轮澄清、历史恢复、导出、5 个错误分支、取消等待、XSS 防护、演示模式、移动端、
  **断线对账**（completed 与 in_progress 两个分支）。
- **代理缓冲**：起了一个「读完再写」的缓冲型代理（模拟 nginx 未关 `proxy_buffering`），
  实测所有事件攒到同一秒到达——确认 §7 坑 5 真实存在。网关已发
  `X-Accel-Buffering: no` 与 `Cache-Control: no-cache`（响应头实测存在），nginx 会认这个头；
  **但 nginx 实机未装、未测**（只验证了头已发出 + 缓冲代理会坏）。
- **断线后前端自动对账**：已实现并在浏览器里验证两个分支，且用真实网关复现过
  「断线→立刻 GET 得 `in_progress`→服务端跑完后 GET 得 `completed`+metrics」。

**仍未验证**：
- nginx / 云 LB 实机（本机没有 nginx；只验证了响应头 + 缓冲代理的反例）。
- 代理对 SSE 的压缩、超时、连接复用等其它行为。

**实测踩到、已修的偏差**：
- 曾用「假图」读快照 → `interrupts` 永空（旧 bug，本轮沿用真实图）
- `clarification` 帧起初不带 usage，导致澄清轮审计 token 记 0 → 已补
- `final` 帧起初去掉了 thread_id → 前端导出要用，已恢复
- **SSE 路径 final 帧漏了 `request_id`**（JSON 路径有）→ 页面页脚显示 `request: —`。
  截图看出来的。已在 `relayEvents` 注入（`injectRequestID`），JSON 与 SSE 行为一致。
- **断线时提前 `break` 图循环** → checkpoint 停在半成品（`next=('validate_sql',)`），
  对账接口见到「无 fatal_error」就谎报 `completed` 但答案是空的。两处修：
  断线后不再 break（让图跑完、checkpoint 落一致终态，只是不再发事件）；
  `snapshot()` 遇到 `next` 非空且无 interrupt 时返回 `status=in_progress`，
  不再当 completed。前端对 `in_progress` 显示「仍在处理中」而非编造结果。

---

## 12. 实现落地（相对设计的偏差与增强）

| 项 | 设计 | 实际实现 | 原因 |
|---|---|---|---|
| 心跳 | 「Python 侧多一层线程+队列桥接，+~50 行」 | 复用工作线程已有的事件队列，消费方在 `queue.get(timeout=15)` 超时产出 `None` → 写 `: ping` | 不需要额外线程；阻塞恰等于「没事件」 |
| 每节点进度 | `stream_mode="updates"` chunk | 同左，节点名映射为类名 + 中文 phase | 与 `node_trace` 一致，前端免映射 |
| `final` 的 thread_id | 设计未明确 | **保留** | 导出与对账都要 |
| 澄清轮 token | 设计未提 | `clarification` 帧也带 usage（Gateway 剥离后进审计） | 否则审计把有功底的轮次记成 0 |
| 统计 | — | Gateway 用 `ResponseController.Flush` 逐帧刷 | `statusWriter` 已实现 `Unwrap()` |

新增测试：`internal/agentclient/sse_test.go`（帧解析 7 例）、
`internal/api/sse_test.go`（透传/剥离/错误/协商/对账 9 例）、
`core.test.mjs` 新增 5 例（拆帧/心跳/CRLF/终态/phase）。
Go `go test ./...` 全过；`node --test core.test.mjs` 16/16 过；eval `--replay` 19 条全绿。
