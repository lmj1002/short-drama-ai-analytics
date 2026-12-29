package api

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/song/shortdrama-gateway/internal/agentclient"
	"github.com/song/shortdrama-gateway/internal/audit"
	"github.com/song/shortdrama-gateway/internal/auth"
	"github.com/song/shortdrama-gateway/internal/ratelimit"
)

// sseAgent 起一个假的 Agent，按给定帧序列回 SSE。
func sseAgent(t *testing.T, frames string) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Accept") != "text/event-stream" {
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"error":{"code":"no_sse","message":"expected sse accept"}}`))
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, frames)
	}))
	t.Cleanup(srv.Close)
	return srv
}

func sseHandler(agentURL string, auditW io.Writer) http.Handler {
	s := New(agentclient.New(agentURL, 5*time.Second))
	return s.Routes(auth.New([]string{"k"}), ratelimit.New(100, 100), audit.NewMiddleware(audit.New(auditW)))
}

func postSSE(h http.Handler, path, body string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	req.Header.Set("X-API-Key", "k")
	req.Header.Set("Accept", "text/event-stream")
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	return rec
}

func TestSSERelayStripsUsage(t *testing.T) {
	agent := sseAgent(t,
		"event: meta\ndata: {\"thread_id\":\"t-1\",\"status\":\"running\"}\n\n"+
			"event: progress\ndata: {\"seq\":1,\"node\":\"ParseIntentNode\"}\n\n"+
			"event: final\ndata: {\"status\":\"completed\",\"final_answer\":\"ok\",\"usage\":{\"llm_calls\":2,\"total_tokens\":99}}\n\n")
	var auditBuf strings.Builder
	rec := postSSE(sseHandler(agent.URL, &auditBuf), "/api/v1/query", `{"question":"q"}`)

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "text/event-stream") {
		t.Errorf("content-type = %q", ct)
	}
	body := rec.Body.String()
	if strings.Contains(body, "usage") {
		t.Errorf("usage leaked to client: %s", body)
	}
	if !strings.Contains(body, `"request_id":`) {
		t.Errorf("final frame must carry request_id like the JSON path: %s", body)
	}
	for _, want := range []string{"event: meta", "event: progress", "event: final", `"final_answer":"ok"`} {
		if !strings.Contains(body, want) {
			t.Errorf("missing %q in:\n%s", want, body)
		}
	}
	// 审计应拿到 final 里的 token，且状态为 completed。
	log := auditBuf.String()
	if !strings.Contains(log, `"status":"completed"`) || !strings.Contains(log, `"total_tokens":99`) {
		t.Errorf("audit missing stream outcome: %s", log)
	}
}

func TestSSEClarificationTerminal(t *testing.T) {
	agent := sseAgent(t,
		"event: meta\ndata: {\"thread_id\":\"t-2\",\"status\":\"running\"}\n\n"+
			"event: clarification\ndata: {\"thread_id\":\"t-2\",\"question\":\"q?\",\"options\":[\"a\"],\"round\":1}\n\n")
	var auditBuf strings.Builder
	rec := postSSE(sseHandler(agent.URL, &auditBuf), "/api/v1/query", `{"question":"q"}`)

	if !strings.Contains(rec.Body.String(), "event: clarification") {
		t.Errorf("body = %s", rec.Body.String())
	}
	if !strings.Contains(auditBuf.String(), `"status":"need_clarification"`) {
		t.Errorf("audit = %s", auditBuf.String())
	}
}

// 上游在没发终态就 EOF：Gateway 必须补一帧 error，不能静默结束。
func TestSSEUpstreamEOFWithoutTerminalEmitsError(t *testing.T) {
	agent := sseAgent(t, "event: meta\ndata: {\"thread_id\":\"t-3\"}\n\n")
	rec := postSSE(sseHandler(agent.URL, io.Discard), "/api/v1/query", `{"question":"q"}`)
	if !strings.Contains(rec.Body.String(), "event: error") {
		t.Errorf("expected synthesized error frame, got: %s", rec.Body.String())
	}
}

// resume 一个已结束的 thread：上游会在开流前回 409 JSON。
// Gateway 必须把 409 透传给客户端，而不是先发一个 200 的空流。
func TestSSEResumeErrorStaysHTTPStatus(t *testing.T) {
	agent := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusConflict)
		_, _ = w.Write([]byte(`{"error":{"code":"not_awaiting_clarification","message":"done"}}`))
	}))
	t.Cleanup(agent.Close)

	rec := postSSE(sseHandler(agent.URL, io.Discard), "/api/v1/query/t/resume", `{"answer":"x"}`)
	if rec.Code != http.StatusConflict {
		t.Fatalf("status = %d body=%s", rec.Code, rec.Body.String())
	}
	if ct := rec.Header().Get("Content-Type"); strings.HasPrefix(ct, "text/event-stream") {
		t.Error("error path must not open an event stream")
	}
}

func TestWantsSSE(t *testing.T) {
	cases := map[string]bool{
		"text/event-stream":                             true,
		"text/event-stream, */*":                        true,
		"application/json, text/event-stream;q=0.9":     true,
		"TEXT/EVENT-STREAM":                             true,
		"application/json":                              false,
		"*/*":                                           false,
		"":                                              false,
	}
	for accept, want := range cases {
		r := httptest.NewRequest(http.MethodPost, "/api/v1/query", nil)
		r.Header.Set("Accept", accept)
		if got := wantsSSE(r); got != want {
			t.Errorf("Accept %q: got %v want %v", accept, got, want)
		}
	}
}

func TestSnapshotPassThrough(t *testing.T) {
	agent := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.URL.Path != "/api/v1/query/t-9" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		_, _ = w.Write([]byte(`{"thread_id":"t-9","status":"completed","final_answer":"ok"}`))
	}))
	t.Cleanup(agent.Close)

	var auditBuf strings.Builder
	h := sseHandler(agent.URL, &auditBuf)
	req := httptest.NewRequest(http.MethodGet, "/api/v1/query/t-9", nil)
	req.Header.Set("X-API-Key", "k")
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)

	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"final_answer":"ok"`) {
		t.Fatalf("status=%d body=%s", rec.Code, rec.Body.String())
	}
	if !strings.Contains(auditBuf.String(), `"status":"completed"`) {
		t.Errorf("snapshot should be audited: %s", auditBuf.String())
	}

	// 404 透传
	req = httptest.NewRequest(http.MethodGet, "/api/v1/query/missing", nil)
	req.Header.Set("X-API-Key", "k")
	rec = httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusNotFound {
		t.Errorf("missing thread: status = %d", rec.Code)
	}
}

func TestStripUsage(t *testing.T) {
	out := stripUsage(`{"status":"completed","usage":{"total_tokens":5},"x":1}`)
	var m map[string]any
	if err := json.Unmarshal(out, &m); err != nil {
		t.Fatal(err)
	}
	if _, ok := m["usage"]; ok {
		t.Error("usage should be removed")
	}
	if m["x"].(float64) != 1 {
		t.Error("other fields must survive")
	}
	// 非法 JSON：原样返回，不吞帧。
	bad := `not json`
	if string(stripUsage(bad)) != bad {
		t.Error("invalid json must pass through unchanged")
	}
}
