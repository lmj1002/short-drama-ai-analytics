package api

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/song/shortdrama-gateway/internal/agentclient"
)

// ③ 超时语义：上游发了 meta 之后卡住（stalled upstream）——
// 网关墙钟到点必须发 error 帧关闭，审计记 stream_wall_clock（而不是误记成 client_disconnected）。
func TestSSEWallClockStalledUpstream(t *testing.T) {
	old := streamWallClock
	streamWallClock = 150 * time.Millisecond
	defer func() { streamWallClock = old }()

	agent := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		fl, _ := w.(http.Flusher)
		w.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(w, "event: meta\ndata: {\"thread_id\":\"t-stall\"}\n\n")
		fl.Flush()
		<-r.Context().Done() // 永远不推进、不发终态
	}))
	t.Cleanup(agent.Close)

	var auditBuf strings.Builder
	start := time.Now()
	rec := postSSE(sseHandler(agent.URL, &auditBuf), "/api/v1/query", `{"question":"q"}`)
	elapsed := time.Since(start)

	if elapsed > 2*time.Second {
		t.Fatalf("stream took %v, wanted bounded by wall clock ~150ms", elapsed)
	}
	body := rec.Body.String()
	if !strings.Contains(body, "event: error") || !strings.Contains(body, "stream_wall_clock") {
		t.Errorf("expected synthesized stream_wall_clock error frame, got: %s", body)
	}
	log := auditBuf.String()
	if !strings.Contains(log, `"error_code":"stream_wall_clock"`) {
		t.Errorf("audit should record stream_wall_clock, got: %s", log)
	}
	if strings.Contains(log, `"status":"client_disconnected"`) {
		t.Errorf("wall-clock expiry must not be labelled client_disconnected: %s", log)
	}
}

// ③ 超时语义：上游连响应头都不回（stalled before headers）——
// ResponseHeaderTimeout 到点后网关回 502，而不是挂 5 分钟。
func TestStreamStalledBeforeHeadersBounded(t *testing.T) {
	old := agentclient.StreamResponseHeaderTimeout
	agentclient.StreamResponseHeaderTimeout = 100 * time.Millisecond
	defer func() { agentclient.StreamResponseHeaderTimeout = old }()

	stall := make(chan struct{})
	agent := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		<-stall // 不写响应头，直到测试结束才释放（避免 httptest.Close 等 handler）
	}))
	t.Cleanup(agent.Close)
	defer close(stall)

	start := time.Now()
	rec := postSSE(sseHandler(agent.URL, io.Discard), "/api/v1/query", `{"question":"q"}`)
	elapsed := time.Since(start)

	if elapsed > 2*time.Second {
		t.Fatalf("gateway waited %v, wanted bounded by ResponseHeaderTimeout ~100ms", elapsed)
	}
	if rec.Code != http.StatusBadGateway {
		t.Fatalf("status = %d, want 502 (agent_unreachable); body=%s", rec.Code, rec.Body.String())
	}
	if !strings.Contains(rec.Body.String(), "agent_unreachable") {
		t.Errorf("body = %s", rec.Body.String())
	}
}
