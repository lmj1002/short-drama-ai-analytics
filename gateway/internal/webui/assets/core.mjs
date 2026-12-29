// Pure presentation/contract helpers; tested with Node's built-in test runner.
export const METRICS = [
  { key: "roi", name: "投放 ROI", note: "（充值金额 + 广告收入）÷ 广告消耗，默认按渠道分组。自然流量无消耗时为 NULL，不是 0。" },
  { key: "ad_spend", name: "广告消耗", note: "按 report_dt 汇总广告消耗，渠道由 channel_id 标识。" },
  { key: "new_users", name: "新增用户", note: "统计窗口内注册的去重用户；投流新增与首看某剧的剧级新增需区分。" },
  { key: "revenue", name: "充值金额", note: "仅统计成功支付。会员合计五种 vip_* 档位；单集、会员、K 币充值分开列示。" },
  { key: "pay_rate", name: "付费率", note: "去重付费用户 ÷ 窗口内去重活跃用户，分母不是注册用户。" },
  { key: "completion_rate", name: "完播率", note: "观看时长达到总时长 75% 的去重用户 ÷ 去重观看用户；排除或告警零时长脏数据。" },
  { key: "drama_retention", name: "剧留存", note: "第 N 集观看人数 ÷ 第 1 集观看人数，排除零时长观看；区别于相邻集续看率。" },
  { key: "ctr", name: "剧级点击率", note: "点击 ÷ 曝光，默认总曝光次数；先处理重复埋点，调整分母须确认口径。" },
  { key: "popup_cvr", name: "弹框转化率", note: "产生 charge 的去重弹窗 ÷ 产生 open 的去重弹窗。分母不是 stay_3s；归因窗口为打开且未退出后的 5 分钟。" },
  { key: "instant_charge_share", name: "秒充占比", note: "未停留 3 秒即充值的弹窗 ÷ 全部充值弹窗。以 popup_id 计数，不按用户去重。" },
];

const percentKeys = new Set(["pay_rate", "completion_rate", "drama_retention", "ctr", "popup_cvr", "instant_charge_share"]);
const ratioColumns = new Set(["ctr", "cvr", "pay_rate", "completion_rate", "retention", "drama_retention", "popup_cvr", "instant_charge_share"]);
const labels = {
  channel: "渠道", channel_name: "渠道", channel_id: "渠道 ID", drama: "剧名", drama_name: "剧名",
  title: "剧名", drama_id: "剧 ID", region: "地区", country: "国家", date: "日期",
  dt: "日期", report_dt: "日期", event_dt: "日期", pay_date: "日期", stat_date: "日期",
  roi: "ROI", payment_amount: "充值金额", pay_amt: "充值金额", ad_revenue: "广告收入",
  ad_rev: "广告收入", ad_spend: "广告消耗", cost: "广告消耗", cost_amt: "广告消耗",
  revenue: "充值金额", amount: "金额", total_amount: "总金额", new_users: "新增用户",
  users: "用户数", user_cnt: "用户数", active_users: "活跃用户", pay_users: "付费用户",
  ctr: "点击率", clicks: "点击数", click: "点击数", exposures: "曝光数", exposure: "曝光数",
  opens: "打开弹窗", charges: "充值弹窗", instant_charges: "秒充弹窗",
  cvr: "转化率", popup_cvr: "弹框转化率", completion_rate: "完播率",
  finishers: "完播用户", viewers: "观看用户", drama_retention: "剧留存",
  base_users: "首集用户", reached_users: "到达用户", sort_seq: "集数",
  payment_type: "支付类型", order_count: "订单数", orders: "订单数",
};

export function numeric(value) {
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  if (typeof value === "string" && /^-?\d+(\.\d+)?$/.test(value)) {
    const n = Number(value);
    return Number.isFinite(n) ? n : null;
  }
  return null;
}

export function formatNumber(value, digits = 2) {
  const n = numeric(value);
  if (n === null) return "—";
  return new Intl.NumberFormat("zh-CN", { maximumFractionDigits: digits }).format(n);
}

export function formatMetric(metric, value = metric.current) {
  const n = numeric(value);
  if (n === null) return "—";
  if (metric.metric_key === "roi") return `${formatNumber(n)}×`;
  if (percentKeys.has(metric.metric_key) || metric.unit === "ratio") return `${formatNumber(n * 100)}%`;
  // The registry specifies "money", not a currency: never invent a ¥/$ prefix.
  return formatNumber(n, metric.unit === "count" ? 0 : 2);
}

export function formatCell(key, value) {
  if (value == null) return "—";
  if (key === "roi" && numeric(value) !== null) return `${formatNumber(value)}×`;
  if (ratioColumns.has(key) && numeric(value) !== null) return `${formatNumber(numeric(value) * 100)}%`;
  if (typeof value === "number") return formatNumber(value, 4);
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

export function columnLabel(key) { return labels[key] || key; }

export function metricLabel(key) {
  return METRICS.find(m => m.key === key)?.name || key;
}

export function safeTraceURL(value) {
  if (typeof value !== "string" || !value) return null;
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) && !url.username && !url.password ? url.href : null;
  } catch { return null; }
}

export function normalizeResponse(raw) {
  if (!raw || !["completed", "need_clarification", "failed"].includes(raw.status)) {
    throw new Error("网关返回了无法识别的业务状态。请检查是否连接到正确的 Go Gateway。");
  }
  if (raw.status === "need_clarification" && (
    typeof raw.thread_id !== "string" || !raw.thread_id ||
    !raw.clarification || typeof raw.clarification.question !== "string"
  )) throw new Error("澄清响应缺少会话 ID 或问题，无法安全续跑。");
  return {
    thread_id: typeof raw.thread_id === "string" ? raw.thread_id : "",
    status: raw.status,
    final_answer: typeof raw.final_answer === "string" ? raw.final_answer : null,
    clarification: raw.clarification ? {
      question: String(raw.clarification.question || ""),
      options: Array.isArray(raw.clarification.options) ? raw.clarification.options.filter(o => typeof o === "string").slice(0, 12) : [],
      round: Number.isInteger(raw.clarification.round) ? raw.clarification.round : 1,
    } : null,
    metrics: Array.isArray(raw.metrics) ? raw.metrics.filter(m => m && typeof m === "object" && !Array.isArray(m)).map(m => ({
      metric_key: typeof m.metric_key === "string" ? m.metric_key : "",
      metric_name: typeof m.metric_name === "string" ? m.metric_name : metricLabel(m.metric_key),
      current: m.current ?? null, previous: m.previous ?? null, reason: m.reason ?? null,
      unit: m.unit ?? null, formula_version: m.formula_version ?? null,
      delta: m.delta && typeof m.delta === "object" ? { pct: m.delta.pct ?? null, abs: m.delta.abs ?? null, reason: m.delta.reason ?? null } : null,
      details: m.details ?? null,
    })) : [],
    warnings: Array.isArray(raw.warnings) ? raw.warnings.map(w => typeof w === "string" ? w : { code: w?.code || "", message: w?.message || "" }) : [],
    trace_url: safeTraceURL(raw.trace_url),
    request_id: typeof raw.request_id === "string" ? raw.request_id : "",
  };
}

export function queryPath(threadID) {
  return threadID ? `/api/v1/query/${encodeURIComponent(threadID)}/resume` : "/api/v1/query";
}

export function errorMessage(status, code, retryAfter) {
  if (status === 401) return "API Key 缺失或无效。请在连接设置中输入网关配置的 Key。";
  if (status === 429) return `请求过于频繁。请${retryAfter ? `等待 ${retryAfter} 秒后` : "稍后"}重试；页面不会自动重发查询。`;
  if (status === 404 && code === "thread_not_found") return "Agent 中找不到此会话，可能已清理。请新建分析，不要继续回答旧的澄清。";
  if (status === 409) return "此会话已结束或已被续跑。请新建分析，避免重复提交澄清。";
  if (status === 503 && code === "service_busy") return "Agent 正忙，请稍后再试。当前问题没有被自动重发。";
  if (status === 502) return "网关无法完成 Agent 请求。请检查 Python 服务与连接状态；服务端可能已执行，不会自动重试。";
  if (status === 400 || status === 422) return "请求未通过校验。请确认问题非空、长度不超过 2000 字。";
  return "请求没有成功完成。请检查服务状态；页面不会自动重复执行查询。";
}

export function chartData(rows) {
  if (!Array.isArray(rows) || rows.length < 2) return null;
  const keys = [...new Set(rows.flatMap(r => r && typeof r === "object" ? Object.keys(r) : []))];
  const labelKey = keys.find(k => ["channel", "channel_name", "drama_name", "title", "region", "country", "date", "dt", "report_dt", "event_dt", "pay_date", "stat_date"].includes(k));
  const valueKey = keys.find(k => ["roi", "revenue", "amount", "new_users", "ctr", "ad_spend", "cost_amt"].includes(k) && rows.some(r => numeric(r?.[k]) !== null));
  if (!labelKey || !valueKey) return null;
  const items = rows.filter(r => r && numeric(r[valueKey]) !== null && numeric(r[valueKey]) >= 0).slice(0, 10);
  const max = Math.max(...items.map(r => numeric(r[valueKey])), 0);
  return items.length && max > 0 ? { labelKey, valueKey, items, max } : null;
}

export function demoResponse(question, threadID = "", round = 0) {
  const id = threadID || `demo-${globalThis.crypto?.randomUUID?.() || Date.now()}`;
  const base = { thread_id: id, status: "completed", metrics: [], warnings: [], trace_url: null, request_id: "demo-local" };
  if (!round && /最好的|表现最好/.test(question) && !/点击率|充值|收入|roi/i.test(question)) {
    return { ...base, status: "need_clarification", final_answer: null, clarification: { question: "“表现最好”需要明确衡量指标。你希望按哪个指标分析？", options: ["ctr", "revenue", "completion_rate"], round: 1 } };
  }
  if (/清空|删除|drop|delete/i.test(question)) return { ...base, status: "failed", final_answer: "此 Agent 只支持运营数据的只读查询，不能修改或清空数据库。" };
  if (/roi|投放|投产/i.test(question) && !round) return {
    ...base, final_answer: "【演示示例】本周 Meta 的投放 ROI 为 1.42×，Google 为 1.18×。自然流量没有广告消耗，ROI 无定义，需要单独展示，不能把它记为 0。",
    metrics: [{ metric_key: "roi", metric_name: "投放 ROI · 分渠道", current: null, reason: "tabular_result", unit: "ratio", formula_version: "1.1", details: [
      { channel: "Meta", payment_amount: 28640, ad_revenue: 2600, ad_spend: 22000, roi: 1.42 },
      { channel: "Google", payment_amount: 19080, ad_revenue: 2160, ad_spend: 18000, roi: 1.18 },
      { channel: "自然流量", payment_amount: 8250, ad_revenue: 0, ad_spend: 0, roi: null },
    ] }],
    warnings: [{ code: "demo", message: "示例未提供上周数据，不展示或推断环比。金额沿用数据源单位，页面不假定币种。" }],
  };
  if (/地区|美国|英国|用户/.test(question) && !round) return {
    ...base, final_answer: "【演示示例】本周美国新增 2,480 位用户，英国新增 1,620 位用户。地区间的差异是数据事实，不能仅凭此结果判断获客原因。",
    metrics: [{ metric_key: "new_users", metric_name: "地区新增用户", current: null, reason: "tabular_result", unit: "count", details: [{ region: "美国", new_users: 2480 }, { region: "英国", new_users: 1620 }] }],
  };
  if (/充值|收入|revenue/.test(question)) return {
    ...base, final_answer: "【演示示例】示例窗口的每日充值金额如下。仅统计成功支付订单，金额来自预设示例，不代表实际数据库结果。",
    metrics: [{ metric_key: "revenue", metric_name: "每日充值金额", current: null, reason: "tabular_result", unit: "money", details: [
      { date: "2026-09-14", revenue: 12680 }, { date: "2026-09-15", revenue: 14920 }, { date: "2026-09-16", revenue: 17340 },
    ] }],
  };
  if (/ctr|点击率|十部剧/.test(question) || round) return {
    ...base, final_answer: "【演示示例】按剧级点击率降序，前三名为《午夜来信》《逆光之城》和《第二次告白》。榜单按点击数 ÷ 曝光次数计算，不代表收入或留存排行。",
    metrics: [{ metric_key: "ctr", metric_name: "剧级点击率榜单", current: null, reason: "tabular_result", unit: "ratio", details: [
      { drama_name: "午夜来信", clicks: 3280, exposures: 20000, ctr: .164 },
      { drama_name: "逆光之城", clicks: 2880, exposures: 20000, ctr: .144 },
      { drama_name: "第二次告白", clicks: 2520, exposures: 20000, ctr: .126 },
      { drama_name: "漫长的夏天", clicks: 2240, exposures: 20000, ctr: .112 },
      { drama_name: "回到相遇那天", clicks: 1980, exposures: 20000, ctr: .099 },
    ] }], warnings: ["演示榜单只有 5 行；真实模式会展示 Agent 返回的实际行数。"],
  };
  return {
    ...base, final_answer: "【演示示例】弹框转化率为 15.91%。分母是打开弹窗数，不是停留 3 秒的弹窗数；实际结果请切换到实时模式查询。",
    metrics: [{ metric_key: "popup_cvr", metric_name: "弹框转化率（预设示例）", current: .1591, previous: .1482, delta: { pct: .073549, abs: .0109 }, unit: "ratio", formula_version: "1.0", details: { opens: 10000, charges: 1591 } }],
    warnings: ["通用演示仅展示弹框转化率的预设示例，不根据输入内容生成实际分析。"],
  };
}

// ---------------------------------------------------------------------------
// SSE 增量解析
//
// 浏览器没有原生可带请求头的 EventSource（且我们需要 POST），所以用 fetch 拿
// ReadableStream 自己解帧。这里是纯函数：吃一段文本，吐出「完整帧」和「残留」。
// 必须处理跨 read() 边界的半帧 —— 网络一次给多少字节无法控制。
// ---------------------------------------------------------------------------

export function createFrameParser() {
  let buffer = "";
  return {
    // push 返回本批完整帧：[{name, data}]。data 已按规范拼接多行。
    push(chunk) {
      buffer += chunk;
      const frames = [];
      let idx;
      // 帧以空行分隔（\n\n 或 \r\n\r\n）。
      while ((idx = buffer.search(/\r?\n\r?\n/)) !== -1) {
        const raw = buffer.slice(0, idx);
        buffer = buffer.slice(idx + buffer.slice(idx).match(/\r?\n\r?\n/)[0].length);
        const frame = parseFrameText(raw);
        if (frame) frames.push(frame);
      }
      return frames;
    },
    get pending() { return buffer; },
  };
}

export function parseFrameText(raw) {
  let name = "message";
  const data = [];
  let hasContent = false;
  for (const line of String(raw).split(/\r?\n/)) {
    if (line.startsWith(":")) continue; // 注释/心跳
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "event") { name = value; hasContent = true; }
    else if (field === "data") { data.push(value); hasContent = true; }
  }
  if (!hasContent) return null;
  return { name, data: data.join("\n") };
}

// 把一帧还原成 normalizeResponse 能吃的对象。
// final/clarification 的 data 是 JSON；解析失败返回 null（调用方按协议错误处理）。
export function frameToResponse(event) {
  let payload;
  try { payload = JSON.parse(event.data); }
  catch { return null; }
  if (event.name === "final") return payload;
  if (event.name === "clarification") {
    return {
      thread_id: payload.thread_id,
      status: "need_clarification",
      clarification: { question: payload.question, options: payload.options, round: payload.round },
      metrics: [], warnings: [], trace_url: null,
    };
  }
  return null;
}

// 进度节点 → 一句人话，用于「处理中」卡片。未知节点用原名，不隐藏。
export function phaseLabel(node) {
  return {
    ParseIntentNode: "理解问题",
    ValidateRequestNode: "校验请求",
    ClarifyNode: "准备澄清",
    GenerateSQLNode: "生成查询",
    ValidateSQLNode: "校验查询",
    RepairSQLNode: "修正查询",
    ExecuteSQLNode: "执行查询",
    CalcNode: "计算指标",
    AnalysisOutputNode: "撰写结论",
    ErrorOutputNode: "整理错误说明",
  }[node] || node || "处理中";
}

// 从 SSE 帧或错误对象里取出 terminal 帧类型；非终态返回 null。
export function terminalKind(event) {
  return event && ["final", "clarification", "error"].includes(event.name) ? event.name : null;
}
