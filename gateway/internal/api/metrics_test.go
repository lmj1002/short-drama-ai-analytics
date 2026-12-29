package api

import (
	"io"
	"net/http"
	"net/http/httptest"
	"regexp"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/song/shortdrama-gateway/internal/agentclient"
	"github.com/song/shortdrama-gateway/internal/audit"
	"github.com/song/shortdrama-gateway/internal/auth"
	"github.com/song/shortdrama-gateway/internal/ratelimit"
)

// 验证：
//  1. /metrics 暴露请求计数 / token 计数；
//  2. 鉴权失败计入 gateway_auth_failed_total；
//  3. Gateway 向上游传 traceparent（W3C 格式）与 X-Request-Id，二者都能回收。
func TestMetricsAndTraceparent(t *testing.T) {
	var mu sync.Mutex
	var gotTraceparent, gotRequestID string
	agent := fakeAgent(t, func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		gotTraceparent = r.Header.Get("traceparent")
		gotRequestID = r.Header.Get("X-Request-Id")
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{
			"thread_id":"t-1","status":"completed","final_answer":"ok",
			"metrics":[],"warnings":[],
			"usage":{"llm_calls":2,"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}
		}`)
	})

	var auditBuf strings.Builder
	s := New(agentclient.New(agent.URL, 5*time.Second))
	h := s.Routes(auth.New([]string{"test-key"}), ratelimit.New(100, 100), audit.NewMiddleware(audit.New(&auditBuf)))

	rec := post(h, "/api/v1/query", "test-key", `{"question":"q"}`)
	if rec.Code != http.StatusOK {
		t.Fatalf("query status = %d body=%s", rec.Code, rec.Body.String())
	}

	mu.Lock()
	tp, rid := gotTraceparent, gotRequestID
	mu.Unlock()
	if !regexp.MustCompile(`^00-[0-9a-f]{32}-[0-9a-f]{16}-01$`).MatchString(tp) {
		t.Fatalf("traceparent = %q, want W3C format", tp)
	}
	if rid == "" {
		t.Fatal("X-Request-Id not propagated to upstream")
	}
	// 审计行里的 trace_id 就是传给上游的 X-Request-Id。
	if !strings.Contains(auditBuf.String(), `"trace_id":"`+rid+`"`) {
		t.Fatalf("audit trace_id not equal X-Request-Id %q: %s", rid, auditBuf.String())
	}

	// 鉴权失败一次
	rec = post(h, "/api/v1/query", "wrong-key", `{"question":"q"}`)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("bad key status = %d", rec.Code)
	}

	mrec := httptest.NewRecorder()
	h.ServeHTTP(mrec, httptest.NewRequest(http.MethodGet, "/metrics", nil))
	if mrec.Code != http.StatusOK {
		t.Fatalf("/metrics status = %d", mrec.Code)
	}
	body := mrec.Body.String()
	for _, want := range []string{
		`gateway_requests_total{route="query",http_status="200"} 1`,
		`gateway_tokens_total{kind="total"} 15`,
		`gateway_llm_calls_total 2`,
		`gateway_auth_failed_total 1`,
		`gateway_requests_total{route="query",http_status="401"} 1`,
		`gateway_request_duration_seconds_bucket{route="query",le="+Inf"} 2`,
	} {
		if !strings.Contains(body, want) {
			t.Errorf("/metrics missing %q\n---\n%s", want, body)
		}
	}
}
