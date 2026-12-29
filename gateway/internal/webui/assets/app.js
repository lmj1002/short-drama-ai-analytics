import {
  METRICS, numeric, formatNumber, formatMetric, formatCell, columnLabel, metricLabel,
  normalizeResponse, queryPath, errorMessage, chartData, demoResponse,
  createFrameParser, frameToResponse, phaseLabel, terminalKind,
} from "./core.mjs";

const $ = id => document.getElementById(id);
const HISTORY_KEY = "frame.history.v1";
const SETTINGS_KEY = "frame.connection.v1";
let sessions = loadHistory();
let settings = loadSettings();
let activeID = null;
let inFlight = null;
let toastTimer;
let healthController = null;
let healthEpoch = 0;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = String(text);
  return node;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.classList.add("icon");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}

function button(text, className, onClick, iconName) {
  const node = el("button", className);
  node.type = "button";
  if (iconName) node.append(icon(iconName));
  node.append(document.createTextNode(text));
  node.addEventListener("click", onClick);
  return node;
}

function toast(message) {
  clearTimeout(toastTimer);
  $("toast").textContent = message;
  $("toast").hidden = false;
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 4500);
}

function loadSettings() {
  try {
    const raw = JSON.parse(sessionStorage.getItem(SETTINGS_KEY) || "{}");
    return { key: typeof raw.key === "string" ? raw.key : "", userID: typeof raw.userID === "string" ? raw.userID : "", demo: raw.demo === true };
  } catch { return { key: "", userID: "", demo: false }; }
}

function loadHistory() {
  try {
    const raw = JSON.parse(localStorage.getItem(HISTORY_KEY) || "[]");
    if (!Array.isArray(raw)) return [];
    return raw.filter(s => s && typeof s.id === "string" && typeof s.question === "string" && Array.isArray(s.messages)).slice(0, 30).map(s => ({
      id: s.id, question: s.question, mode: s.mode === "demo" ? "demo" : "live",
      threadID: typeof s.threadID === "string" ? s.threadID : "",
      awaiting: s.awaiting === true && s.status !== "running",
      status: s.status === "running" ? "interrupted" : s.status,
      createdAt: s.createdAt,
      messages: s.messages.filter(m => m && ["user", "response", "error"].includes(m.kind)).slice(-60).map(m => {
        if (m.kind === "response") return { kind: m.kind, response: normalizeResponse(m.response) };
        if (m.kind === "user") return { kind: m.kind, text: String(m.text || "").slice(0, 2000) };
        return { kind: m.kind, text: String(m.text || ""), code: String(m.code || "") };
      }),
    }));
  } catch { return []; }
}

function saveHistory() {
  sessions = sessions.slice(0, 30);
  try { localStorage.setItem(HISTORY_KEY, JSON.stringify(sessions)); }
  catch { toast("浏览器存储不可用或已满。当前分析仍可使用，但历史无法保存。"); }
}

function current() { return sessions.find(s => s.id === activeID); }

function closeSidebar() {
  $("sidebar").classList.remove("open");
  $("sidebar-backdrop").hidden = true;
  $("mobile-menu").setAttribute("aria-expanded", "false");
}

function busyGuard() {
  if (!inFlight) return false;
  toast("当前分析仍在执行，请等待完成，或先停止等待。");
  return true;
}

function newQuery() {
  if (busyGuard()) return;
  activeID = null;
  $("question").value = "";
  render();
  closeSidebar();
  $("question").focus();
}

function renderHistory() {
  const list = $("history-list");
  list.replaceChildren();
  if (!sessions.length) {
    list.append(el("div", "history-empty", "你的分析会出现在这里。\n从右侧选一个问题开始吧。"));
    return;
  }
  for (const s of sessions) {
    const item = button("", `history-item${s.id === activeID ? " active" : ""}`, () => {
      if (busyGuard()) return;
      activeID = s.id;
      // Restore the originating mode so demonstration threads never hit a live API.
      if ((s.mode === "demo") !== settings.demo) {
        settings.demo = s.mode === "demo";
        persistSettings();
        refreshHealth();
      }
      $("question").value = "";
      render();
      closeSidebar();
    }, "chat");
    item.title = s.question;
    item.setAttribute("aria-current", s.id === activeID ? "true" : "false");
    item.append(el("span", "", s.question));
    if (s.mode === "demo") item.append(el("small", "demo-history", "演示"));
    list.append(item);
  }
}

function syncComposer() {
  const s = current();
  $("send-button").disabled = !!inFlight || !$("question").value.trim();
  $("question").disabled = !!inFlight;
  $("character-count").textContent = `${$("question").value.length} / 2000`;
  $("clarification-hint").hidden = !s?.awaiting;
  $("question").placeholder = s?.awaiting ? "回答 Agent 的澄清问题，或点击上方选项…" : s?.threadID ? "继续提问将开始新的独立分析（不继承上一条上下文）" : "问问你的数据，例如：这周投放 ROI 怎么样？";
  $("send-button").setAttribute("aria-label", s?.awaiting ? "发送澄清回答" : "发送问题");
}

function render() {
  renderHistory();
  const s = current();
  $("welcome").hidden = !!s;
  $("messages").replaceChildren();
  $("messages").hidden = !s;
  $("demo-banner").hidden = !settings.demo;
  $("mode-button").classList.toggle("demo", settings.demo);
  $("mode-label").textContent = settings.demo ? "演示模式" : "实时连接";
  $("composer-mode").textContent = settings.demo ? "预设示例" : "只读查询";
  for (const [index, m] of (s?.messages || []).entries()) {
    $("messages").append(renderMessage(m, s, index));
  }
  if (s?.status === "interrupted") {
    const notice = el("div", "warnings", "上次请求的等待已中断，无法确认服务端最终状态。请新建分析；页面不会自动重发或重复续跑。");
    $("messages").append(notice);
  }
  if (inFlight) $("messages").append(renderPending());
  syncComposer();
}

function assistantShell(status) {
  const wrapper = el("article", "message assistant-message");
  const heading = el("div", "assistant-heading");
  const avatar = el("span", "assistant-avatar");
  avatar.append(icon("spark"));
  heading.append(avatar, el("span", "", "Frame Agent"), el("span", "message-status", status));
  wrapper.append(heading);
  return wrapper;
}

// Minimal text formatting, never interpreting model output as HTML.
function richText(text) {
  const node = el("div", "answer-text");
  for (const paragraph of String(text).split(/\n\s*\n/)) {
    const p = el("p");
    for (const part of paragraph.split(/(\*\*[^*]+\*\*|`[^`]+`)/g)) {
      if (part.startsWith("**") && part.endsWith("**")) p.append(el("strong", "", part.slice(2, -2)));
      else if (part.startsWith("`") && part.endsWith("`")) p.append(el("code", "", part.slice(1, -1)));
      else p.append(document.createTextNode(part));
    }
    node.append(p);
  }
  return node;
}

function renderMessage(message, session, index) {
  if (message.kind === "user") {
    const wrapper = el("article", "message user-message");
    wrapper.append(el("div", "user-bubble", message.text));
    return wrapper;
  }
  if (message.kind === "error") {
    const wrapper = assistantShell("请求未完成");
    const card = el("div", "answer-card error-card");
    card.append(richText(message.text), el("code", "error-code", message.code));
    if (message.code === "unauthorized") card.append(button("检查连接设置", "answer-action", openSettings, "settings"));
    wrapper.append(card);
    return wrapper;
  }
  const response = message.response;
  const label = { completed: "分析完成", need_clarification: `需要补充 · 第 ${response.clarification?.round || 1} 轮`, failed: "分析未完成" }[response.status];
  const wrapper = assistantShell(`${session.mode === "demo" ? "演示 · " : ""}${label}`);
  const card = el("div", `answer-card${response.status === "failed" ? " error-card" : ""}`);
  if (response.status === "need_clarification") {
    card.append(el("h3", "clarify-title", "先确认一下，让答案更准确"));
    card.append(richText(response.clarification.question));
    const options = el("div", "clarify-options");
    for (const option of response.clarification.options) {
      const btn = button(metricLabel(option), "clarify-option", () => submit(option));
      // Only the latest awaiting response can be resumed.
      btn.disabled = !!inFlight || !session.awaiting || index !== session.messages.length - 1;
      btn.title = option;
      options.append(btn);
    }
    card.append(options, el("p", "result-caption", "点击一个选项，或在下方输入补充信息。续跑使用同一个 thread_id。"));
  } else {
    card.append(richText(response.final_answer || (response.status === "failed" ? "Agent 未能完成分析。请换一个更明确的问题再试。" : "查询已完成，结构化结果如下。")));
    if (response.metrics.length) card.append(renderMetrics(response.metrics));
  }
  if (response.warnings.length) {
    const warnings = el("div", "warnings");
    for (const warning of response.warnings) warnings.append(el("div", "", typeof warning === "string" ? warning : warning.message || warning.code));
    card.append(warnings);
  }
  const footer = el("div", "answer-footer");
  const requestInfo = el("span", "", `request: ${response.request_id || "—"}`);
  requestInfo.title = `thread: ${response.thread_id || "—"}`;
  footer.append(requestInfo);
  if (response.trace_url) {
    const link = el("a", "answer-action", "查看 Trace");
    link.href = response.trace_url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.prepend(icon("link"));
    footer.append(link);
  } else {
    footer.append(el("span", "", session.mode === "demo" ? "预设示例 · 无 Trace" : "Trace 未启用"));
  }
  footer.append(button("复制", "answer-action", () => copyText(response.final_answer || response.clarification?.question || "无文本结果"), "copy"));
  footer.append(button("导出", "answer-action", () => exportResponse(response, session.mode), "layers"));
  card.append(footer);
  wrapper.append(card);
  return wrapper;
}

function renderMetrics(metrics) {
  const fragment = document.createDocumentFragment();
  const scalar = metrics.filter(m => m.reason !== "tabular_result");
  if (scalar.length) {
    const grid = el("div", "metric-grid");
    for (const m of scalar) {
      const tile = el("div", "metric-tile");
      tile.append(el("span", "metric-tile-label", m.metric_name || metricLabel(m.metric_key)), el("div", "metric-tile-value", formatMetric(m)));
      if (numeric(m.current) === null) {
        tile.append(el("div", "metric-tile-note", `无法计算 / 无数据${m.reason ? ` · ${m.reason}` : ""}，不是 0`));
      } else if (m.delta && numeric(m.delta.pct) !== null) {
        const pct = numeric(m.delta.pct);
        tile.append(el("div", `metric-tile-note ${pct >= 0 ? "positive" : "negative"}`, `${pct >= 0 ? "↑" : "↓"} ${formatNumber(Math.abs(pct) * 100)}% 相对上期`));
        tile.append(el("div", "metric-tile-note", `上期 ${formatMetric(m, m.previous)}`));
      } else if (m.unit === "money") {
        tile.append(el("div", "metric-tile-note", "金额 · 数据源单位（币种未声明）"));
      } else {
        tile.append(el("div", "metric-tile-note", `注册表口径${m.formula_version ? ` v${m.formula_version}` : ""}`));
      }
      grid.append(tile);
    }
    fragment.append(grid);
  }
  for (const m of metrics) {
    const rows = Array.isArray(m.details) ? m.details : m.details && typeof m.details === "object" ? [m.details] : [];
    if (!rows.length) continue;
    const section = el("section", "result-section");
    section.append(el("h3", "", `${m.metric_name || metricLabel(m.metric_key)} · 数据明细`));
    section.append(renderTable(rows));
    const chart = chartData(rows);
    if (chart) section.append(renderChart(chart));
    fragment.append(section);
  }
  return fragment;
}

function renderTable(rows) {
  const wrapper = el("div");
  const scroll = el("div", "table-scroll");
  scroll.tabIndex = 0;
  scroll.setAttribute("aria-label", "数据表格，可横向滚动");
  const table = el("table", "result-table");
  const columns = [...new Set(rows.flatMap(r => r && typeof r === "object" ? Object.keys(r) : []))];
  const head = el("thead");
  const headerRow = el("tr");
  for (const key of columns) {
    const th = el("th", "", columnLabel(key));
    th.scope = "col";
    th.title = key;
    headerRow.append(th);
  }
  head.append(headerRow);
  const body = el("tbody");
  for (const row of rows.slice(0, 100)) {
    const tr = el("tr");
    for (const key of columns) {
      const value = row?.[key];
      const td = el("td", numeric(value) !== null ? "numeric" : "", formatCell(key, value));
      td.title = formatCell(key, value);
      tr.append(td);
    }
    body.append(tr);
  }
  table.append(head, body);
  scroll.append(table);
  wrapper.append(scroll, el("p", "result-caption", `${rows.length > 100 ? `显示前 100 / ${rows.length} 行，导出可查看完整返回数据` : `共 ${rows.length} 行`} · “—”代表 NULL 或缺失值，不代表 0。`));
  return wrapper;
}

function renderChart(data) {
  const chart = el("div", "chart");
  chart.setAttribute("aria-label", `${columnLabel(data.valueKey)}对比图`);
  for (const item of data.items) {
    const row = el("div", "chart-row");
    const meter = el("meter");
    meter.min = 0;
    meter.max = data.max;
    meter.value = numeric(item[data.valueKey]);
    meter.setAttribute("aria-label", `${item[data.labelKey]}：${formatCell(data.valueKey, item[data.valueKey])}`);
    row.append(el("span", "", item[data.labelKey]), meter, el("span", "", formatCell(data.valueKey, item[data.valueKey])));
    chart.append(row);
  }
  chart.append(el("p", "result-caption", `按返回顺序绘制${data.items.length === 10 ? "，最多 10 行" : ""} · ${columnLabel(data.valueKey)} · NULL 与负值不绘制`));
  return chart;
}

function renderPending() {
  const wrapper = assistantShell("处理中");
  const card = el("div", "pending-card");
  const content = el("div");
  // 流式模式下 inFlight.phase 会被进度帧更新。
  const phase = inFlight?.phase ? phaseLabel(inFlight.phase) : null;
  content.append(
    el("span", "", settings.demo ? "正在加载演示示例…" : phase ? `Agent 正在${phase}…` : "Agent 正在处理你的问题…"),
    el("small", "", settings.demo ? "演示示例不会调用模型。" : "查询结果到达后会逐段更新；真实查询可能需要 8–40 秒。"),
  );
  card.append(el("span", "spinner"), content, button("停止等待", "answer-action", () => inFlight?.controller.abort(), "close"));
  wrapper.append(card);
  return wrapper;
}

// 从 fetch 响应里逐帧读取 SSE，返回终态响应对象。
// 纯逻辑（拆帧、认终态）在 core.mjs，这里只负责网络与 UI 回调。
async function readEventStream(httpResponse, signal, onProgress, onMeta) {
  if (!httpResponse.body) throw Object.assign(new Error("当前浏览器不支持流式响应。"), { code: "no_stream" });
  const parser = createFrameParser();
  const reader = httpResponse.body.getReader();
  const decoder = new TextDecoder();
  let terminal = null;

  // 收到终态就停止读取；否则一直读到流自然结束（服务端会主动关流）。
  while (!terminal) {
    const { value, done } = await reader.read();
    if (done) break;
    for (const frame of parser.push(decoder.decode(value, { stream: true }))) {
      if (frame.name === "meta") {
        // 第一帧就拿到 thread_id：断线对账要靠它，不能等终态。
        try { onMeta?.(JSON.parse(frame.data)); } catch { /* ignore */ }
        continue;
      }
      if (frame.name === "progress") {
        try { onProgress?.(JSON.parse(frame.data)); } catch { /* 进度帧坏了不影响结果 */ }
        continue;
      }
      if (frame.name === "error") {
        let payload = {};
        try { payload = JSON.parse(frame.data); } catch { /* ignore */ }
        throw Object.assign(
          new Error(payload.message || "Agent 处理过程中出错。"),
          { code: payload.code || "stream_error", status: 200 },
        );
      }
      terminal = frameToResponse(frame);
      if (terminal) break;
      // meta 帧只用于拿 thread_id；其它未知帧忽略。
    }
  }
  if (signal.aborted) throw new DOMException("Aborted", "AbortError");
  if (!terminal) throw Object.assign(new Error("连接在返回结果前结束。"), { code: "stream_truncated" });
  return terminal;
}

async function submit(explicitText) {
  if (inFlight) return;
  const text = (typeof explicitText === "string" ? explicitText : $("question").value).trim();
  if (!text || text.length > 2000) {
    toast("请输入 1–2000 字的问题或澄清回答。");
    return;
  }
  if (!settings.demo && !settings.key) {
    $("question").value = text;
    syncComposer();
    toast("先输入 Gateway API Key，或开启演示模式体验页面。");
    openSettings();
    return;
  }
  let s = current();
  // A completed query is not conversational memory: start a fresh Agent thread.
  if (!s || (!s.awaiting && s.threadID) || s.status === "interrupted" || (s.mode === "demo") !== settings.demo) {
    s = { id: crypto.randomUUID(), question: text, mode: settings.demo ? "demo" : "live", threadID: "", awaiting: false, status: "idle", createdAt: new Date().toISOString(), messages: [] };
    sessions.unshift(s);
    activeID = s.id;
  }
  const threadID = s.awaiting ? s.threadID : "";
  const priorAwaiting = s.awaiting;
  const previousResponse = [...s.messages].reverse().find(m => m.kind === "response")?.response;
  s.messages.push({ kind: "user", text });
  s.status = "running";
  $("question").value = "";
  const controller = new AbortController();
  inFlight = { controller, sessionID: s.id };
  saveHistory();
  render();
  scrollToLatest();
  let timedOut = false;
  const timeout = setTimeout(() => { timedOut = true; controller.abort(); }, 120000);
  try {
    let response;
    if (settings.demo) {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(resolve, 650);
        controller.signal.addEventListener("abort", () => { clearTimeout(timer); reject(new DOMException("Aborted", "AbortError")); }, { once: true });
      });
      response = normalizeResponse(demoResponse(text, threadID, previousResponse?.clarification?.round || 0));
    } else {
      const payload = threadID ? { answer: text } : { question: text };
      if (settings.userID) payload.user_id = settings.userID;
      const httpResponse = await fetch(queryPath(threadID), {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-API-Key": settings.key,
          // 协商 SSE。服务端据此开流；若上游在开流前失败（401/409/…），
          // 仍返回普通 JSON 错误，下面的 !ok 分支照常处理。
          "Accept": "text/event-stream",
        },
        body: JSON.stringify(payload), signal: controller.signal, cache: "no-store", credentials: "omit", redirect: "error",
      });

      if (!httpResponse.ok) {
        // 鉴权/限流/会话错误：上游没有开流，回的是 JSON。
        let body = {};
        try {
          const contentType = httpResponse.headers.get("Content-Type") || "";
          body = contentType.includes("application/json") ? await httpResponse.json() : {};
          if (!contentType.includes("application/json")) throw new Error("not json");
        } catch { /* 非 JSON 错误体：用状态码兜底 */ }
        const error = new Error(errorMessage(httpResponse.status, body.error?.code, httpResponse.headers.get("Retry-After")));
        error.code = body.error?.code || `http_${httpResponse.status}`;
        error.status = httpResponse.status;
        throw error;
      }

      // 200：SSE 流。逐帧读取，进度节点实时更新「处理中」卡片。
      const contentType = httpResponse.headers.get("Content-Type") || "";
      if (!contentType.includes("text/event-stream")) {
        // 网关没开流（例如被中间层转成整包 JSON）：退化为整包解析。
        response = normalizeResponse(await httpResponse.json());
      } else {
        response = normalizeResponse(await readEventStream(httpResponse, controller.signal, progress => {
          if (!inFlight) return;
          inFlight.phase = progress?.node || inFlight.phase;
          const pending = document.querySelector(".pending-card");
          if (pending) {
            const label = pending.querySelector("div > span");
            if (label) label.textContent = `Agent 正在${phaseLabel(inFlight.phase)}…`;
          }
        }, meta => {
          // meta 一到达就记下 thread_id，断线时对账要用。
          if (meta?.thread_id) { s.threadID = meta.thread_id; saveHistory(); }
        }));
      }
    }
    s.messages.push({ kind: "response", response });
    s.threadID = response.thread_id;
    s.awaiting = response.status === "need_clarification";
    s.status = response.status;
  } catch (error) {
    const interrupted = error.name === "AbortError" || !error.status || error.status >= 500 && error.code !== "service_busy";
    s.awaiting = !interrupted && ![404, 409].includes(error.status) && priorAwaiting;
    s.status = interrupted ? "interrupted" : "error";
    let text = error.name === "AbortError" ? (timedOut ? "等待已超过 120 秒，页面已停止等待。服务端可能仍在执行，请不要重复续跑。" : "已停止等待。此操作不保证取消服务端执行；请新建分析。") : error instanceof TypeError ? "无法连接到网关。请检查服务、网络和端口；服务端是否已执行无法确认，不会自动重试。" : error.message;
    let code = error.name === "AbortError" ? (timedOut ? "client_timeout" : "client_cancelled") : error.code || "invalid_response";

    // 仅「非用户主动取消」的中断（网络错误 / 120s 超时）才对账：
    // 主动点「停止等待」表示不想再等了，再发请求会让人困惑。
    // 对账是只读 GET，绝不重跑查询。
    const userCancelled = code === "client_cancelled";
    if (interrupted && !userCancelled && !settings.demo && s.threadID) {
      const reconciled = await reconcile(s);
      if (reconciled && reconciled.status !== "in_progress") {
        s.messages.push({ kind: "response", response: reconciled });
        s.threadID = reconciled.thread_id;
        s.awaiting = reconciled.status === "need_clarification";
        s.status = reconciled.status;
        toast("连接中断，已从服务端对账恢复结果。");
      } else if (reconciled?.status === "in_progress") {
        // 服务端还没算完：不改 status 为 completed，也不编造结果。
        s.messages.push({ kind: "error", text: `${text}（服务端仍在处理中，暂未拿到最终结果；请稍后重试或新建分析。）`, code });
      } else {
        s.messages.push({ kind: "error", text: `${text}（已尝试对账，仍未取到最终结果。）`, code });
      }
    } else {
      s.messages.push({ kind: "error", text, code });
    }
  } finally {
    clearTimeout(timeout);
    inFlight = null;
    saveHistory();
    render();
    scrollToLatest();
    $("question").focus({ preventScroll: true });
  }
}

// 对账：只读 GET，不推进图。失败（如网络仍断）返回 null，绝不再抛。
// 服务端可能回 in_progress（图还没跑完）——它不是可渲染的最终结果，
// 但也不能当错误：原样返回，调用方据此决定文案。
async function reconcile(session) {
  try {
    const response = await fetch(`/api/v1/query/${encodeURIComponent(session.threadID)}`, {
      headers: { "X-API-Key": settings.key },
      cache: "no-store", credentials: "omit", redirect: "error",
    });
    if (!response.ok) return null;
    const body = await response.json();
    if (body?.status === "in_progress") return { status: "in_progress", thread_id: body.thread_id };
    return normalizeResponse(body);
  } catch { return null; }
}

function scrollToLatest() {
  requestAnimationFrame(() => {
    $("query-form").scrollIntoView({ block: "end", behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
  });
}

async function copyText(text) {
  try {
    if (!navigator.clipboard) throw new Error("Clipboard unavailable");
    await navigator.clipboard.writeText(text);
    toast("已复制答案。");
  } catch { toast("浏览器不允许访问剪贴板，请手动选中答案复制。"); }
}

function exportResponse(response, mode) {
  const blob = new Blob([JSON.stringify({ mode, ...response }, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const link = el("a");
  link.href = url;
  // Never use untrusted IDs as filenames.
  link.download = `frame-analysis-${Date.now()}.json`;
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function openSettings() {
  if (busyGuard()) return;
  $("api-key").value = settings.key;
  $("user-id").value = settings.userID;
  $("demo-mode").checked = settings.demo;
  $("gateway-origin").textContent = location.origin;
  $("settings-dialog").showModal();
}

function persistSettings() {
  try { sessionStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); }
  catch { toast("标签页存储不可用，连接设置只会保留到页面刷新。"); }
}

function renderHealth(report, demo = false) {
  const ok = report?.status === "ok";
  const summary = $("health-summary");
  summary.className = `health-summary${ok ? "" : " down"}`;
  summary.replaceChildren(el("span", `status-dot${ok ? "" : " down"}`), document.createTextNode(demo ? "演示上下文 · 非实时探测" : ok ? "所有组件运行正常" : "服务未就绪 · 请检查连接"));
  const components = report?.components || {};
  const list = $("component-list");
  list.replaceChildren();
  for (const [key, label] of [["gateway", "Go Gateway"], ["mysql", "MySQL 数据库"], ["checkpointer", "会话存储"], ["model", "语言模型"]]) {
    const component = key === "gateway" ? { status: report?.gateway } : components[key];
    const row = el("div", "component-row");
    const ready = component?.status === "ok";
    const value = demo ? "预设示例" : ready ? (key === "model" ? component.name || "已配置" : `${component.latency_ms !== undefined ? `${component.latency_ms} ms · ` : ""}正常`) : component ? "不可用" : "未知";
    row.append(el("span", "", label), el("span", ready || demo ? "" : "down", value));
    if (component?.error) row.title = component.error;
    list.append(row);
  }
  $("anchor-date").textContent = components.model?.anchor_date || "—";
  $("database-name").textContent = demo ? "演示数据 · 预设示例" : components.mysql?.database || "MySQL · 合成业务数据";
}

async function refreshHealth() {
  const epoch = ++healthEpoch;
  healthController?.abort();
  if (settings.demo) {
    $("refresh-health").disabled = false;
    renderHealth({ status: "ok", gateway: "ok", components: { model: { anchor_date: "2026-09-16" } } }, true);
    return;
  }
  healthController = new AbortController();
  const controller = healthController;
  const timeout = setTimeout(() => controller.abort(), 7000);
  $("refresh-health").disabled = true;
  try {
    const response = await fetch("/api/v1/health", { signal: controller.signal, cache: "no-store", credentials: "omit", redirect: "error" });
    const report = await response.json();
    // A different service can return a valid JSON envelope on this port.
    if (!["ok", "down", "degraded"].includes(report.status) || report.gateway !== "ok") throw new Error("Not a gateway health response");
    if (epoch === healthEpoch) renderHealth(report);
  } catch {
    if (epoch === healthEpoch) renderHealth({ status: "down" });
  } finally {
    clearTimeout(timeout);
    if (epoch === healthEpoch) $("refresh-health").disabled = false;
  }
}

$("query-form").addEventListener("submit", event => { event.preventDefault(); submit(); });
$("question").addEventListener("input", syncComposer);
$("question").addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); submit(); }
});
document.addEventListener("keydown", event => {
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k" && !document.querySelector("dialog[open]")) { event.preventDefault(); newQuery(); }
});
$("new-query").addEventListener("click", newQuery);
$("workbench").addEventListener("click", () => { closeSidebar(); $("question").focus(); });
for (const id of ["settings-button", "profile-settings", "mode-button"]) $(id).addEventListener("click", openSettings);
$("metrics-guide").addEventListener("click", () => { closeSidebar(); $("guide-dialog").showModal(); });
$("refresh-health").addEventListener("click", refreshHealth);
$("context-toggle").addEventListener("click", () => {
  $("context-dialog").append($("context-panel"));
  $("context-dialog").showModal();
});
$("context-dialog").addEventListener("close", () => {
  document.querySelector(".content-grid").append($("context-panel"));
});
$("clear-history").addEventListener("click", () => { if (!busyGuard()) $("confirm-dialog").showModal(); });
$("confirm-clear").addEventListener("click", () => {
  sessions = [];
  activeID = null;
  saveHistory();
  $("confirm-dialog").close();
  render();
  toast("本地分析历史已清空。");
});
$("mobile-menu").addEventListener("click", () => {
  const open = $("sidebar").classList.toggle("open");
  $("sidebar-backdrop").hidden = !open;
  $("mobile-menu").setAttribute("aria-expanded", String(open));
});
$("sidebar-backdrop").addEventListener("click", closeSidebar);
$("settings-form").addEventListener("submit", event => {
  event.preventDefault();
  const modeChanged = settings.demo !== $("demo-mode").checked;
  settings = { key: $("api-key").value.trim(), userID: $("user-id").value.trim(), demo: $("demo-mode").checked };
  persistSettings();
  $("settings-dialog").close();
  // Remove the key from the hidden input after saving, not just from history.
  $("api-key").value = "";
  if (modeChanged) activeID = null;
  render();
  refreshHealth();
  toast(settings.demo ? "已切换到演示模式，所有结果明确标注为示例。" : "已保存连接设置。API Key 会在首次查询时验证。");
});
$("forget-key").addEventListener("click", () => {
  settings.key = "";
  $("api-key").value = "";
  persistSettings();
  toast("已从当前标签页清除 API Key。");
});
$("settings-dialog").addEventListener("close", () => { $("api-key").value = ""; });
document.querySelectorAll("[data-close]").forEach(node => node.addEventListener("click", () => $(node.dataset.close).close()));
document.querySelectorAll("[data-question]").forEach(node => node.addEventListener("click", () => {
  if (busyGuard()) return;
  if (current()?.awaiting) {
    toast("请先回答当前澄清，或点击“新建分析”开始独立问题。");
    return;
  }
  $("question").value = node.dataset.question;
  syncComposer();
  if ($("context-dialog").open) $("context-dialog").close();
  $("question").focus();
}));
for (const metric of METRICS) {
  const item = el("div", "guide-item");
  item.append(el("strong", "", metric.name), el("code", "", metric.key), el("p", "", metric.note));
  $("guide-list").append(item);
}
window.addEventListener("beforeunload", event => {
  if (inFlight) { event.preventDefault(); event.returnValue = ""; }
});
document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshHealth(); });
// Health probes only; NEVER automatically repeat a query or resume.
setInterval(() => { if (!document.hidden) refreshHealth(); }, 60000);
render();
refreshHealth();
