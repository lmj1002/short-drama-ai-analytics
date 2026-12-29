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

// 起一个假的 Agent（httptest），响应由调用方指定。
func fakeAgent(t *testing.T, handler http.HandlerFunc) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(handler)
	t.Cleanup(srv.Close)
	return srv
}

func buildHandler(agentURL string, auditW io.Writer) http.Handler {
	s := New(agentclient.New(agentURL, 5*time.Second))
	return s.Routes(
		auth.New([]string{"test-key"}),
		ratelimit.New(100, 100),
		audit.NewMiddleware(audit.New(auditW)),
	)
}

func post(h http.Handler, path, key, body string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	if key != "" {
		req.Header.Set("X-API-Key", key)
	}
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	return rec
}

func TestQueryClarificationPassThrough(t *testing.T) {
	agent := fakeAgent(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{
			"thread_id":"t-1","status":"need_clarification","final_answer":null,
			"clarification":{"question":"按哪个指标？","options":["ctr","revenue"],"round":1},
			"metrics":[],"warnings":[],"usage":{"llm_calls":1,"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}
		}`))
	})
	var auditBuf strings.Builder
	h := buildHandler(agent.URL, &auditBuf)

	rec := post(h, "/api/v1/query", "test-key", `{"question":"前十是谁"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d body=%s", rec.Code, rec.Body.String())
	}

	var resp map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	if resp["status"] != "need_clarification" {
		t.Errorf("status = %v", resp["status"])
	}
	clar, _ := resp["clarification"].(map[string]any)
	if clar == nil || clar["round"].(float64) != 1 {
		t.Errorf("clarification = %v", resp["clarification"])
	}
	if _, leaked := resp["usage"]; leaked {
		t.Error("usage must not be exposed to clients (audit-only)")
	}
	if resp["request_id"] == "" {
		t.Error("request_id missing")
	}

	logLine := auditBuf.String()
	if !strings.Contains(logLine, `"status":"need_clarification"`) ||
		!strings.Contains(logLine, `"total_tokens":15`) ||
		!strings.Contains(logLine, `"question":"前十是谁"`) {
		t.Errorf("audit line missing expected fields: %s", logLine)
	}
}

func TestResumeErrorCodesPassThrough(t *testing.T) {
	agent := fakeAgent(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusNotFound)
		_, _ = w.Write([]byte(`{"error":{"code":"thread_not_found","message":"gone"}}`))
	})
	h := buildHandler(agent.URL, io.Discard)

	rec := post(h, "/api/v1/query/nope/resume", "test-key", `{"answer":"x"}`)
	if rec.Code != http.StatusNotFound {
		t.Fatalf("status = %d body=%s", rec.Code, rec.Body.String())
	}
	var resp map[string]map[string]string
	_ = json.Unmarshal(rec.Body.Bytes(), &resp)
	if resp["error"]["code"] != "thread_not_found" {
		t.Errorf("error code = %v", resp)
	}
}

func TestAuthAndValidationBeforeUpstream(t *testing.T) {
	called := false
	agent := fakeAgent(t, func(w http.ResponseWriter, r *http.Request) {
		called = true
		_, _ = w.Write([]byte(`{}`))
	})
	h := buildHandler(agent.URL, io.Discard)

	if rec := post(h, "/api/v1/query", "", `{"question":"x"}`); rec.Code != http.StatusUnauthorized {
		t.Errorf("no key: %d", rec.Code)
	}
	if rec := post(h, "/api/v1/query", "test-key", `{"question":""}`); rec.Code != http.StatusBadRequest {
		t.Errorf("empty question: %d", rec.Code)
	}
	if rec := post(h, "/api/v1/query", "test-key", `{"question":"x","bogus":1}`); rec.Code != http.StatusBadRequest {
		t.Errorf("unknown field: %d", rec.Code)
	}
	if called {
		t.Error("upstream must not be called for rejected requests")
	}
}

func TestHealthReflectsDegradedUpstream(t *testing.T) {
	agent := fakeAgent(t, func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusServiceUnavailable)
		_, _ = w.Write([]byte(`{"status":"degraded","components":{"mysql":{"status":"down"}}}`))
	})
	h := buildHandler(agent.URL, io.Discard)

	req := httptest.NewRequest(http.MethodGet, "/api/v1/health", nil)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("status = %d body=%s", rec.Code, rec.Body.String())
	}
	if !strings.Contains(rec.Body.String(), `"mysql"`) {
		t.Errorf("component detail lost: %s", rec.Body.String())
	}
}

func TestWorkbenchDoesNotWeakenAPIAuth(t *testing.T) {
	called := false
	agent := fakeAgent(t, func(w http.ResponseWriter, r *http.Request) {
		called = true
	})
	var auditBuf strings.Builder
	h := buildHandler(agent.URL, &auditBuf)
	for _, path := range []string{"/", "/assets/app.js", "/assets/core.mjs"} {
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
		if rec.Code != http.StatusOK {
			t.Errorf("GET %s without key: status=%d", path, rec.Code)
		}
	}
	if auditBuf.Len() != 0 {
		t.Error("static assets must not appear in API audit logs")
	}
	rec := post(h, "/api/v1/query", "", `{"question":"x"}`)
	if rec.Code != http.StatusUnauthorized {
		t.Errorf("query without key: status=%d", rec.Code)
	}
	if called {
		t.Error("static assets or unauthenticated queries must not contact Agent")
	}
	if !strings.Contains(auditBuf.String(), `"error_code":"unauthorized"`) {
		t.Error("API requests must still be audited")
	}
}
