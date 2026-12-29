import test from "node:test";
import assert from "node:assert/strict";
import {
  METRICS, numeric, formatMetric, formatCell, normalizeResponse, safeTraceURL,
  queryPath, errorMessage, chartData, demoResponse,
} from "./core.mjs";

test("registry overview has exactly ten unique metric keys", () => {
  assert.equal(METRICS.length, 10);
  assert.equal(new Set(METRICS.map(m => m.key)).size, 10);
});

test("NULL, missing and invalid values are never presented as zero", () => {
  for (const value of [null, undefined, "", " ", NaN, Infinity, false, {}]) {
    assert.equal(numeric(value), null);
    assert.equal(formatMetric({ metric_key: "ctr", current: value }), "—");
  }
  assert.equal(formatMetric({ metric_key: "ctr", current: 0 }), "0%");
  assert.equal(formatCell("roi", null), "—");
});

test("format percent, ROI and amounts without inventing a currency", () => {
  assert.equal(formatMetric({ metric_key: "ctr", current: .1591 }), "15.91%");
  assert.equal(formatMetric({ metric_key: "roi", current: 1.42 }), "1.42×");
  assert.equal(formatMetric({ metric_key: "revenue", current: 12345.67, unit: "money" }), "12,345.67");
  assert.equal(formatCell("ctr", "0.1591"), "15.91%");
  assert.equal(formatCell("roi", "1.42"), "1.42×");
});

test("public response normalization strips internal fields and preserves all rows", () => {
  const response = normalizeResponse({
    thread_id: "http-1", status: "completed", final_answer: "测试",
    metrics: [{ metric_key: "ctr", current: null, reason: "tabular_result", details: [{ title: "A", ctr: .1 }, { title: "B", ctr: 0 }], sql: "SELECT secret" }],
    usage: { total_tokens: 99 }, sql: "SELECT secret", trace_url: "http://localhost:3030/project/1/traces/2",
  });
  assert.equal(response.metrics[0].current, null);
  assert.equal(response.metrics[0].details.length, 2);
  assert.ok(!("usage" in response));
  assert.ok(!("sql" in response));
  assert.ok(!("sql" in response.metrics[0]));
  assert.equal(response.trace_url, "http://localhost:3030/project/1/traces/2");
});

test("reject foreign service envelopes and malformed clarification responses", () => {
  assert.throws(() => normalizeResponse({ result: { code: 401 } }));
  assert.throws(() => normalizeResponse({ status: "need_clarification", clarification: { question: "which?" } }));
  assert.throws(() => normalizeResponse({ status: "need_clarification", thread_id: "t" }));
});

test("clarification preserves raw option values and round", () => {
  const response = normalizeResponse({ status: "need_clarification", thread_id: "t", clarification: { question: "哪个指标？", options: ["ctr", "revenue", 42], round: 2 } });
  assert.deepEqual(response.clarification.options, ["ctr", "revenue"]);
  assert.equal(response.clarification.round, 2);
});

test("Trace links allow only credential-free HTTP(S) absolute URLs", () => {
  for (const url of ["javascript:alert(1)", "data:text/html,test", "/trace/1", "http://user:key@host/trace", null]) {
    assert.equal(safeTraceURL(url), null);
  }
  assert.equal(safeTraceURL("https://example.com/trace/1"), "https://example.com/trace/1");
});

test("resume uses encoded thread ID, not path interpolation", () => {
  assert.equal(queryPath(""), "/api/v1/query");
  assert.equal(queryPath("a/b?x=1"), "/api/v1/query/a%2Fb%3Fx%3D1/resume");
});

test("charts never turn NULL into zero or reorder results", () => {
  const data = chartData([{ channel: "自然流量", roi: null }, { channel: "Meta", roi: 1.4 }, { channel: "Google", roi: 0 }, { channel: "负值", roi: -1 }]);
  assert.equal(data.max, 1.4);
  assert.deepEqual(data.items.map(r => r.channel), ["Meta", "Google"]);
  assert.equal(chartData([{ channel: "A", roi: null }, { channel: "B", roi: null }]), null);
});

test("HTTP errors offer stable branches without automatic retries", () => {
  assert.match(errorMessage(401, "unauthorized"), /API Key/);
  assert.match(errorMessage(429, "rate_limited", "3"), /3 秒/);
  assert.match(errorMessage(404, "thread_not_found"), /新建分析/);
  assert.match(errorMessage(409, "not_awaiting_clarification"), /重复/);
  assert.match(errorMessage(502, "agent_unreachable"), /可能已执行/);
});

test("demo mode is explicit, preserves clarification thread and never creates Trace URLs", () => {
  const initial = demoResponse("这周表现最好的十部剧是哪些？");
  assert.equal(initial.status, "need_clarification");
  assert.match(initial.thread_id, /^demo-/);
  const resumed = normalizeResponse(demoResponse("ctr", initial.thread_id, initial.clarification.round));
  assert.equal(resumed.thread_id, initial.thread_id);
  assert.equal(resumed.status, "completed");
  assert.match(resumed.final_answer, /演示示例/);
  assert.equal(resumed.trace_url, null);
});

import { createFrameParser, frameToResponse, phaseLabel, terminalKind } from "./core.mjs";

test("SSE parser assembles frames split across chunk boundaries", () => {
  const p = createFrameParser();
  // 半帧：还没遇到空行，不应产出事件。
  assert.deepEqual(p.push("event: meta\ndata: {\"thread_id\":"), []);
  // 同一个 JSON 值被拆在两个 chunk 里，补齐后应产出完整帧。
  const frames = p.push("\"t-1\"}\n\n");
  assert.equal(frames.length, 1);
  assert.equal(frames[0].name, "meta");
  assert.equal(frames[0].data, `{"thread_id":"t-1"}`);
});

test("SSE parser yields multiple frames from one chunk and skips heartbeats", () => {
  const p = createFrameParser();
  const frames = p.push(": ping\n\nevent: progress\ndata: {\"seq\":1}\n\nevent: final\ndata: {}\n\n");
  assert.deepEqual(frames.map(f => f.name), ["progress", "final"]);
});

test("SSE parser handles CRLF frame separators", () => {
  const p = createFrameParser();
  const frames = p.push("event: x\r\ndata: 1\r\n\r\n");
  assert.equal(frames.length, 1);
  assert.equal(frames[0].data, "1");
});

test("frameToResponse turns final and clarification into normalizable objects", () => {
  const final = frameToResponse({ name: "final", data: `{"status":"completed","final_answer":"ok","metrics":[],"warnings":[]}` });
  assert.equal(normalizeResponse(final).status, "completed");
  const clar = frameToResponse({ name: "clarification", data: `{"thread_id":"t","question":"q?","options":["a","b"],"round":2}` });
  const norm = normalizeResponse(clar);
  assert.equal(norm.status, "need_clarification");
  assert.equal(norm.clarification.round, 2);
  assert.deepEqual(norm.clarification.options, ["a", "b"]);
  // 非终态或坏 JSON 返回 null，而不是抛异常打断流。
  assert.equal(frameToResponse({ name: "progress", data: "{}" }), null);
  assert.equal(frameToResponse({ name: "final", data: "not json" }), null);
});

test("phaseLabel and terminalKind describe progress nodes", () => {
  assert.equal(phaseLabel("GenerateSQLNode"), "生成查询");
  assert.equal(phaseLabel("UnknownNode"), "UnknownNode");
  assert.equal(terminalKind({ name: "final" }), "final");
  assert.equal(terminalKind({ name: "progress" }), null);
  assert.equal(terminalKind(null), null);
});
