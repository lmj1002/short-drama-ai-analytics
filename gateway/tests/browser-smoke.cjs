// Optional browser checks against a running gateway.
// Requires Playwright and a Chromium browser ONLY for testing, not for the UI.
// PLAYWRIGHT_MODULE may point to an existing Playwright installation.
// CHROME_PATH may select an existing Chrome executable.
// By default all query/resume requests are intercepted: no LLM calls or real keys.
// Opt-in FRAME_LIVE_CHECK=1 sends ONE real read-only query using a local gateway
// key from FRAME_API_KEY or .env.gateway. Never logs the key.
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || "playwright");

const baseURL = process.env.FRAME_BASE_URL || "http://127.0.0.1:8081";
const screenshotDir = process.env.FRAME_SCREENSHOT_DIR;
const requests = [];
const browserErrors = [];
const queue = [];
const completed = {
  thread_id: "test-1", status: "completed", final_answer: "弹框转化率为 **15.91%**。数字来自确定性计算，NULL 不是 0。",
  metrics: [
    { metric_key: "popup_cvr", metric_name: "弹框转化率", current: .1591, previous: .1482, delta: { pct: .073549 }, unit: "ratio", details: { opens: 10000, charges: 1591 } },
    { metric_key: "roi", metric_name: "自然流量 ROI", current: null, reason: "zero_denominator", unit: "ratio" },
    { metric_key: "new_users", metric_name: "新增用户", current: 0, unit: "count" },
  ],
  warnings: [{ code: "quality", message: "NULL 值不可用 0 替代。" }],
  trace_url: "http://localhost:3030/project/test/traces/test", request_id: "browser-test",
};

// The UI now negotiates SSE. Successful fixtures are replayed as an event stream;
// error fixtures stay plain JSON, exactly like the real gateway (it only opens a
// stream after the upstream has already accepted the request).
function sseBody(body) {
  const threadID = body?.thread_id || "";
  const lines = [
    "event: meta",
    `data: ${JSON.stringify({ thread_id: threadID, status: "running" })}`,
    "",
  ];
  // 一个进度帧，验证「处理中」卡片按节点更新。
  lines.push("event: progress", `data: ${JSON.stringify({ seq: 1, node: "GenerateSQLNode", elapsed_ms: 120 })}`, "");
  if (body?.status === "need_clarification") {
    lines.push("event: clarification", `data: ${JSON.stringify({ thread_id: threadID, question: body.clarification.question, options: body.clarification.options, round: body.clarification.round })}`, "");
  } else {
    const { thread_id, status, final_answer, metrics, warnings, trace_url } = body;
    lines.push("event: final", `data: ${JSON.stringify({ thread_id, status, final_answer, metrics, warnings, trace_url, request_id: "browser-test" })}`, "");
  }
  return lines.join("\n") + "\n";
}

(async () => {
  const browser = await chromium.launch({
    headless: true,
    ...(process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : {}),
  });
  try {
    const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, acceptDownloads: true });
    const page = await context.newPage();
    page.on("pageerror", error => browserErrors.push(error.message));
    page.on("console", message => {
      // Deliberate 4xx/5xx fixtures produce Chromium resource warnings.
      if (message.type() === "error" && !/Failed to load resource: the server responded with a status of (401|429|404|409|502)/.test(message.text())) browserErrors.push(message.text());
    });
    await page.route("**/api/v1/query**", async route => {
      const req = route.request();
      const method = req.method();
      const pathname = new URL(req.url()).pathname;
      // GET 是对账请求：只读，直接从 reconcile 队列取。
      if (method === "GET") {
        const item = queue.shift();
        requests.push({ path: pathname, method, key: req.headers()["x-api-key"] });
        if (!item) {
          browserErrors.push("Unexpected reconcile request");
          return route.fulfill({ status: 404, json: { error: { code: "thread_not_found", message: "no fixture" } } });
        }
        return route.fulfill({ status: item.status || 200, json: item.body }).catch(() => {});
      }
      const item = queue.shift();
      requests.push({ path: pathname, body: req.postDataJSON(), key: req.headers()["x-api-key"] });
      if (!item) {
        browserErrors.push("Unexpected query request");
        return route.fulfill({ status: 500, json: { error: { code: "unexpected", message: "Unexpected request" } } });
      }
      if (item.delay) await new Promise(resolve => setTimeout(resolve, item.delay));
      if (item.partial) {
        // 只发 meta 就结束：模拟「连接在终态前中断」。前端应记下 thread_id 并去对账。
        const threadID = item.threadID || "recon-1";
        const body = ["event: meta", `data: ${JSON.stringify({ thread_id: threadID, status: "running" })}`, ""].join("\n") + "\n";
        return route.fulfill({
          status: 200,
          headers: { "Content-Type": "text/event-stream; charset=utf-8" },
          body,
        }).catch(() => {});
      }
      if (!item.status || item.status < 400) {
        // 成功：回 SSE（与真实网关「开流后 200 + 事件」一致）。
        await route.fulfill({
          status: 200,
          headers: { "Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-cache" },
          body: sseBody(item.body || completed),
        }).catch(() => {});
      } else {
        // 错误：不开流，回普通 JSON 错误体。
        await route.fulfill({ status: item.status, headers: item.headers || {}, json: item.body }).catch(() => {});
      }
    });
    await page.goto(baseURL);
    await page.locator("#welcome").waitFor();
    await page.waitForFunction(() => !document.getElementById("health-summary").textContent.includes("正在"));
    assert.match(await page.title(), /Frame/);
    if (screenshotDir) {
      await fs.mkdir(screenshotDir, { recursive: true });
      await page.screenshot({ path: path.join(screenshotDir, "desktop-home.png"), fullPage: true });
    }
    await page.locator(".suggestion").first().click();
    assert.match(await page.locator("#question").inputValue(), /ROI/);
    await page.locator("#send-button").click();
    await page.locator("#settings-dialog[open]").waitFor();
    assert.equal(requests.length, 0, "missing key must not send a request");
    await page.locator("#api-key").fill("browser-test-key");
    await page.locator("#settings-form button[type=submit]").click();
    queue.push({ body: completed });
    await page.locator("#send-button").click();
    await page.locator(".metric-tile-value").first().waitFor();
    assert.deepEqual(await page.locator(".metric-tile-value").allTextContents(), ["15.91%", "—", "0"]);
    assert.equal(requests[0].key, "browser-test-key");
    assert.equal(requests[0].path, "/api/v1/query");
    const history = await page.evaluate(() => localStorage.getItem("frame.history.v1"));
    assert.ok(!history.includes("browser-test-key"), "API Key must not enter history");
    const traceLink = page.locator(".answer-action", { hasText: "查看 Trace" });
    assert.equal(await traceLink.getAttribute("rel"), "noopener noreferrer");
    if (screenshotDir) await page.screenshot({ path: path.join(screenshotDir, "desktop-result.png"), fullPage: true });
    const downloadPromise = page.waitForEvent("download");
    await page.locator(".answer-action", { hasText: "导出" }).click();
    const download = await downloadPromise;
    const exported = JSON.parse(await fs.readFile(await download.path(), "utf8"));
    assert.equal(exported.mode, "live");
    assert.equal(exported.metrics[1].current, null);
    assert.ok(!JSON.stringify(exported).includes("browser-test-key"));

    // Two clarification rounds, including reload recovery and raw option mapping.
    await page.locator("#new-query").click();
    queue.push({ body: { ...completed, thread_id: "clarify-1", status: "need_clarification", final_answer: null, metrics: [], clarification: { question: "按哪个指标？", options: ["ctr", "revenue"], round: 1 } } });
    await page.locator("#question").fill("这周表现最好的十部剧？");
    await page.locator("#question").press("Enter");
    await page.locator(".clarify-option").first().waitFor();
    assert.equal(await page.locator("#clarification-hint").isVisible(), true);
    await page.reload();
    await page.locator(".history-item").first().click();
    await page.locator(".clarify-option").first().waitFor();
    queue.push({ body: { ...completed, thread_id: "clarify-1", status: "need_clarification", final_answer: null, metrics: [], clarification: { question: "请确认排序", options: ["按点击率降序"], round: 2 } } });
    await page.locator(".clarify-option").first().click();
    await page.waitForFunction(() => document.querySelectorAll(".clarify-option").length === 3);
    assert.equal(requests.at(-1).path, "/api/v1/query/clarify-1/resume");
    assert.equal(requests.at(-1).body.answer, "ctr");
    queue.push({ body: { ...completed, thread_id: "clarify-1" } });
    await page.locator(".clarify-option").last().click();
    await page.locator(".metric-tile-value").first().waitFor();
    assert.equal(requests.at(-1).body.answer, "按点击率降序");
    assert.equal(await page.locator("#clarification-hint").isVisible(), false);
    assert.equal(await page.locator(".clarify-option:enabled").count(), 0);

    // A completed query starts a new query, never resumes the old thread.
    queue.push({ body: completed });
    await page.locator("#question").fill("今天新增用户是多少？");
    await page.locator("#question").press("Enter");
    await page.locator(".metric-tile-value").first().waitFor();
    assert.equal(requests.at(-1).path, "/api/v1/query");
    assert.equal(requests.at(-1).body.question, "今天新增用户是多少？");

    // Untrusted model text is text, and unsafe Trace URLs are not rendered.
    await page.locator("#new-query").click();
    queue.push({ body: { ...completed, final_answer: "<img src=x onerror=alert(1)> **安全文本**", trace_url: "javascript:alert(1)" } });
    await page.locator("#question").fill("安全渲染测试");
    await page.locator("#send-button").click();
    await page.locator(".metric-tile-value").first().waitFor();
    assert.equal(await page.locator(".answer-text img").count(), 0);
    assert.match(await page.locator(".answer-text").textContent(), /<img/);
    assert.equal(await page.locator(".answer-action", { hasText: "查看 Trace" }).count(), 0);

    // HTTP rejection branches: all use explicit user retry, no background retry.
    for (const item of [
      { status: 401, code: "unauthorized", text: "API Key" },
      { status: 429, code: "rate_limited", text: "等待 3 秒", headers: { "Retry-After": "3" } },
      { status: 404, code: "thread_not_found", text: "新建分析" },
      { status: 409, code: "not_awaiting_clarification", text: "重复" },
      { status: 502, code: "agent_unreachable", text: "可能已执行" },
    ]) {
      await page.locator("#new-query").click();
      queue.push({ status: item.status, headers: item.headers, body: { error: { code: item.code, message: "test" } } });
      await page.locator("#question").fill(`错误分支 ${item.status}`);
      await page.locator("#send-button").click();
      await page.locator(".error-code").waitFor();
      assert.match(await page.locator(".error-card").textContent(), new RegExp(item.text));
      const count = requests.length;
      await page.waitForTimeout(200);
      assert.equal(requests.length, count);
    }

    // SSE 在终态前中断：前端应记住 meta 里的 thread_id，主动 GET 对账并把结果补回来。
    await page.locator("#new-query").click();
    // 队列：第一条给 POST（只发 meta 的截断流），第二条给随后的 GET 对账。
    queue.push({ partial: true, threadID: "recon-1" });
    queue.push({ body: { ...completed, thread_id: "recon-1" } });
    await page.locator("#question").fill("断线对账测试");
    await page.locator("#send-button").click();
    // 对账结果应被渲染成正常答案卡片（而不是错误卡片）。
    await page.locator(".answer-card").first().waitFor({ timeout: 5000 });
    assert.match(await page.locator(".answer-card").first().textContent(), /弹框转化率/);
    assert.equal(requests.at(-1).method, "GET");
    assert.equal(requests.at(-1).path, "/api/v1/query/recon-1");
    assert.equal(await page.locator(".error-code").count(), 0, "reconciled answer must not show an error card");

    // 对账拿到 in_progress（服务端还没算完）：不得谎报完成，也不得编造结果。
    await page.locator("#new-query").click();
    queue.push({ partial: true, threadID: "recon-2" });
    queue.push({ body: { thread_id: "recon-2", status: "in_progress" } });
    await page.locator("#question").fill("断线对账-仍在处理");
    await page.locator("#send-button").click();
    await page.locator(".error-code").waitFor({ timeout: 5000 });
    assert.match(await page.locator(".error-card").textContent(), /仍在处理中/);
    assert.equal(await page.locator(".answer-card:not(.error-card)").count(), 0, "in_progress must not render an answer card");

    // Cancellation must not silently re-send a query.
    await page.locator("#new-query").click();
    queue.push({ body: completed, delay: 1000 });
    await page.locator("#question").fill("停止等待测试");
    await page.locator("#send-button").click();
    await page.locator(".pending-card").waitFor();
    await page.waitForTimeout(150);
    await page.locator(".pending-card button").click();
    await page.locator(".error-code").waitFor();
    assert.match(await page.locator(".error-code").textContent(), /client_cancelled/);
    assert.equal(await page.locator("#clarification-hint").isVisible(), false);
    await page.waitForTimeout(1100);

    // Demo is opt-in and never calls the actual query API.
    await page.locator("#settings-button").click();
    await page.locator("#demo-mode").check();
    await page.locator("#settings-form button[type=submit]").click();
    const beforeDemo = requests.length;
    await page.locator("#question").fill("这周投放 ROI 怎么样？");
    await page.locator("#send-button").click();
    await page.locator(".result-table").waitFor();
    assert.equal(requests.length, beforeDemo);
    assert.equal(await page.locator("#demo-banner").isVisible(), true);
    assert.match(await page.locator(".answer-text").textContent(), /演示示例/);
    assert.equal(await page.locator(".result-table tbody tr").count(), 3);

    // Mobile layout, menu, modal and absence of horizontal overflow.
    await page.setViewportSize({ width: 390, height: 844 });
    await page.locator("#new-query").evaluate(node => node.click());
    await page.locator("#mobile-menu").click();
    assert.equal(await page.locator("#sidebar").evaluate(node => node.classList.contains("open")), true);
    await page.locator("#sidebar-backdrop").click({ position: { x: 340, y: 400 } });
    assert.equal(await page.locator("#sidebar").evaluate(node => node.classList.contains("open")), false);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    if (screenshotDir) await page.screenshot({ path: path.join(screenshotDir, "mobile-home.png"), fullPage: true });
    await page.locator("#context-toggle").click();
    await page.locator("#context-dialog[open]").waitFor();
    assert.match(await page.locator("#anchor-date").textContent(), /2026-09-16/);
    await page.locator('[data-close="context-dialog"]').click();
    await page.locator("#settings-button").click();
    assert.equal(await page.locator("#settings-dialog").isVisible(), true);
    await page.locator('[data-close="settings-dialog"]').click();
    await page.locator("#mobile-menu").click();
    await page.locator("#clear-history").click();
    await page.locator("#confirm-clear").click();
    assert.equal(await page.locator(".history-item").count(), 0);
    assert.deepEqual(browserErrors, [], "browser errors / CSP violations");
    assert.equal(queue.length, 0, "all fixtures consumed");
    console.log(JSON.stringify({ passed: true, mockedRequests: requests.length, browserErrors, screenshots: screenshotDir || null }, null, 2));
    await context.close();
    if (process.env.FRAME_LIVE_CHECK === "1") {
      const file = await fs.readFile(".env.gateway", "utf8");
      const raw = process.env.FRAME_API_KEY || file.match(/^GATEWAY_API_KEYS\s*=\s*(.+)$/m)?.[1]?.trim().replace(/^["']|["']$/g, "");
      const key = raw?.split(",")[0].trim();
      assert.ok(key, "live check requires a local gateway API key");
      const liveContext = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
      const livePage = await liveContext.newPage();
      const liveErrors = [];
      livePage.on("pageerror", e => liveErrors.push(e.message));
      await livePage.goto(baseURL);
      await livePage.locator("#settings-button").click();
      await livePage.locator("#api-key").fill(key);
      await livePage.locator("#user-id").fill("frame-browser-smoke");
      await livePage.locator("#settings-form button[type=submit]").click();

      const responsePromise = livePage.waitForResponse(r => new URL(r.url()).pathname === "/api/v1/query" && r.request().method() === "POST", { timeout: 120000 });
      await livePage.locator("#question").fill("今天解锁弹框的转化率怎么样？");
      await livePage.locator("#send-button").click();
      const response = await responsePromise;
      assert.equal(response.status(), 200);
      // 真实查询回 SSE。页面自身已消费 body，不能在这里 response.text()——
      // 从渲染结果断言，这恰恰证明「流被前端正确解析并渲染」。
      assert.match(response.headers()["content-type"] || "", /text\/event-stream/);

      // 进度节点应实时出现在「处理中」卡片（SSE progress 帧生效）。
      const sawPhase = await livePage
        .waitForFunction(() => /Agent 正在(理解问题|校验请求|生成查询|执行查询|计算指标|撰写结论|修正查询)…/.test(document.querySelector(".pending-card")?.textContent || ""), null, { timeout: 120000 })
        .then(() => true).catch(() => false);

      // 终态：指标卡渲染出来，首格是弹框转化率。
      await livePage.locator(".metric-tile-value").first().waitFor({ timeout: 120000 });
      assert.match(await livePage.locator(".answer-card").textContent(), /弹框转化率/);
      const tileValue = (await livePage.locator(".metric-tile-value").first().textContent()).trim();
      assert.match(tileValue, /%|—/, "popup CVR should render as a percentage or NULL dash");
      // 请求 ID 与 thread 出现在页脚（证明 final 帧带回了 thread_id）。
      const requestInfo = await livePage.locator(".answer-footer > span").first().getAttribute("title");
      assert.match(requestInfo || "", /thread: http-/, "final frame must carry thread_id");
      assert.deepEqual(liveErrors, [], "no page errors during live query");
      if (screenshotDir) await livePage.screenshot({ path: path.join(screenshotDir, "live-result.png"), fullPage: true });
      console.log(JSON.stringify({ liveCheck: "passed", status: "completed", sawProgressNodes: sawPhase, metricTile: tileValue }, null, 2));
      await liveContext.close();
    }
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
