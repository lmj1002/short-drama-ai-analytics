// Package api：HTTP 路由与 handler。
//
// 路由用标准库 ServeMux（Go 1.22 的 method 模式），不引 Gin/Echo。
// 中间件顺序：audit（最外，审计所有请求）→ auth → ratelimit → 业务。
package api

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/song/shortdrama-gateway/internal/agentclient"
	"github.com/song/shortdrama-gateway/internal/audit"
	"github.com/song/shortdrama-gateway/internal/auth"
	"github.com/song/shortdrama-gateway/internal/metrics"
	"github.com/song/shortdrama-gateway/internal/ratelimit"
	"github.com/song/shortdrama-gateway/internal/webui"
)

type Server struct {
	agent   *agentclient.Client
	metrics *metrics.Registry
}

func New(agent *agentclient.Client) *Server {
	return &Server{agent: agent, metrics: metrics.NewRegistry()}
}

type queryRequest struct {
	Question string `json:"question"`
	UserID   string `json:"user_id"`
}

type resumeRequest struct {
	Answer string `json:"answer"`
	UserID string `json:"user_id"`
}

// PublicQueryResponse 是给前端的响应：剔除 usage（走审计）与完整 SQL 等内部字段。
type PublicQueryResponse struct {
	ThreadID  string        `json:"thread_id"`
	Status    string        `json:"status"`
	Answer    *string       `json:"final_answer"`
	Clarify   *ClarifyBlock `json:"clarification,omitempty"`
	Metrics   []any         `json:"metrics"`
	Warnings  []any         `json:"warnings"`
	TraceURL  *string       `json:"trace_url"`
	RequestID string        `json:"request_id"`
}

type ClarifyBlock struct {
	Question string   `json:"question"`
	Options  []string `json:"options"`
	Round    int      `json:"round"`
}

func (s *Server) Routes(authMW *auth.Middleware, rl *ratelimit.Limiter, auditMW *audit.Middleware) http.Handler {
	protected := http.NewServeMux()
	protected.HandleFunc("POST /api/v1/query", s.handleQuery)
	protected.HandleFunc("POST /api/v1/query/{thread_id}/resume", s.handleResume)
	protected.HandleFunc("GET /api/v1/query/{thread_id}", s.handleSnapshot)

	apiMux := http.NewServeMux()
	apiMux.HandleFunc("GET /api/v1/health", s.handleHealth) // 探活不鉴权，部署探针要用
	apiMux.Handle("/api/v1/", authMW.Wrap(rl.Wrap(protected)))

	mux := http.NewServeMux()
	// /metrics 不鉴权、不进审计（Prometheus 抓取用），与 /health 同级。
	mux.Handle("GET /metrics", s.metrics.Handler())
	// 指标中间件放在 audit 内层：这样它能在请求结束后读到 audit.Entry
	// （业务终态 / token / client_disconnected），又不会把 /metrics 自身算进去。
	mux.Handle("/api/", auditMW.Wrap(s.metricsMiddleware(apiMux)))
	webui.Register(mux) // 静态页面不鉴权，也不混入 API 审计日志。
	return mux
}

// routeLabel 把 URL 路径归一化成低基数标签（不能把 thread_id 放进 label）。
func routeLabel(r *http.Request) string {
	p := r.URL.Path
	switch {
	case p == "/api/v1/query":
		return "query"
	case strings.HasSuffix(p, "/resume") && strings.HasPrefix(p, "/api/v1/query/"):
		return "resume"
	case strings.HasPrefix(p, "/api/v1/query/") && r.Method == http.MethodGet:
		return "snapshot"
	case p == "/api/v1/health":
		return "health"
	default:
		return "other"
	}
}

// metricStatusWriter 捕获真实 HTTP 状态码。
//
// ★ 不能读 audit.Entry.HTTPStatus：audit 中间件在 next 返回之后才回填它，
// 内层 metrics 中间件读到的永远是 0（会把 401/429 全记成 200）。
type metricStatusWriter struct {
	http.ResponseWriter
	status int
}

func (w *metricStatusWriter) WriteHeader(code int) {
	if w.status == 0 {
		w.status = code
	}
	w.ResponseWriter.WriteHeader(code)
}

func (w *metricStatusWriter) Write(b []byte) (int, error) {
	if w.status == 0 {
		w.status = http.StatusOK
	}
	return w.ResponseWriter.Write(b)
}

func (w *metricStatusWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }

// metricsMiddleware 记录请求数 / 时延 / 在途数，并从审计条目补充业务结果计数。
func (s *Server) metricsMiddleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		route := routeLabel(r)
		m := s.metrics
		m.GaugeAdd("gateway_in_flight_requests", 1, metrics.Label{K: "route", V: route})
		defer func() {
			m.GaugeAdd("gateway_in_flight_requests", -1, metrics.Label{K: "route", V: route})
			m.Observe("gateway_request_duration_seconds", time.Since(start).Seconds(), metrics.Label{K: "route", V: route})
		}()

		sw := &metricStatusWriter{ResponseWriter: w}
		next.ServeHTTP(sw, r)

		code := sw.status
		if code == 0 {
			code = http.StatusOK
		}
		status := strconv.Itoa(code)
		if e := audit.EntryFrom(r.Context()); e != nil {
			if e.TotalTokens > 0 {
				m.Add("gateway_tokens_total", float64(e.TotalTokens), metrics.Label{K: "kind", V: "total"})
			}
			if e.LLMCalls > 0 {
				m.Add("gateway_llm_calls_total", float64(e.LLMCalls))
			}
			if e.Status == "client_disconnected" {
				m.Inc("gateway_client_disconnected_total")
			}
		}
		switch code {
		case http.StatusTooManyRequests:
			m.Inc("gateway_rate_limited_total")
		case http.StatusUnauthorized:
			m.Inc("gateway_auth_failed_total")
		case http.StatusServiceUnavailable, http.StatusBadGateway, http.StatusGatewayTimeout:
			m.Inc("gateway_upstream_error_total")
		}
		m.Inc("gateway_requests_total",
			metrics.Label{K: "route", V: route},
			metrics.Label{K: "http_status", V: status})
	})
}

func (s *Server) handleHealth(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
	defer cancel()

	h, err := s.agent.Health(ctx)
	if err != nil {
		audit.SetEntryStatus(r.Context(), "http_error", http.StatusServiceUnavailable, "agent_unreachable")
		writeJSON(w, http.StatusServiceUnavailable, map[string]any{
			"status":  "down",
			"gateway": "ok",
			"agent":   map[string]string{"status": "unreachable", "error": err.Error()},
		})
		return
	}

	status := http.StatusOK
	gwStatus := "ok"
	if h.Status != "ok" {
		status = http.StatusServiceUnavailable
		gwStatus = "degraded"
	}
	audit.SetEntryStatus(r.Context(), gwStatus, status, "")
	writeJSON(w, status, map[string]any{
		"status":     h.Status,
		"gateway":    "ok",
		"components": h.Raw["components"],
	})
}

func (s *Server) handleQuery(w http.ResponseWriter, r *http.Request) {
	var req queryRequest
	if err := decodeJSON(w, r, &req); err != nil {
		audit.SetEntryStatus(r.Context(), "http_error", http.StatusBadRequest, "invalid_request")
		writeError(w, http.StatusBadRequest, "invalid_request", err.Error())
		return
	}
	if req.Question == "" {
		audit.SetEntryStatus(r.Context(), "http_error", http.StatusBadRequest, "invalid_request")
		writeError(w, http.StatusBadRequest, "invalid_request", "question 不能为空")
		return
	}
	if e := audit.EntryFrom(r.Context()); e != nil {
		e.Question = req.Question
	}

	if wantsSSE(r) {
		s.streamQuery(w, r, req)
		return
	}

	out, err := s.agent.Query(r.Context(), req.Question, req.UserID)
	if err != nil {
		s.fail(w, r, err)
		return
	}
	s.respond(w, r, out)
}

func (s *Server) handleResume(w http.ResponseWriter, r *http.Request) {
	threadID := r.PathValue("thread_id")
	var req resumeRequest
	if err := decodeJSON(w, r, &req); err != nil {
		audit.SetEntryStatus(r.Context(), "http_error", http.StatusBadRequest, "invalid_request")
		writeError(w, http.StatusBadRequest, "invalid_request", err.Error())
		return
	}
	if req.Answer == "" {
		audit.SetEntryStatus(r.Context(), "http_error", http.StatusBadRequest, "invalid_request")
		writeError(w, http.StatusBadRequest, "invalid_request", "answer 不能为空")
		return
	}

	if wantsSSE(r) {
		s.streamResume(w, r, threadID, req)
		return
	}

	out, err := s.agent.Resume(r.Context(), threadID, req.Answer, req.UserID)
	if err != nil {
		s.fail(w, r, err)
		return
	}
	s.respond(w, r, out)
}

// streamQuery / streamResume 打开一条 SSE。
//
// ★ 关键约定：在确认上游返回了流（状态码 < 400）之前，绝不写响应头。
// 否则「resume 已结束的 thread」这种错误会先发一个 200 的空流，客户端
// 再也拿不到 409 —— 前端依赖这个码分支。
func (s *Server) streamQuery(w http.ResponseWriter, r *http.Request, req queryRequest) {
	// ★ 墙钟 ctx 必须传给上游请求本身：只包一层 relayEvents 的 ctx 不够——
	// 上游卡住时 relayEvents 正阻塞在 body 读取上，ctx 到点不会解除阻塞。
	ctx, cancel := context.WithTimeout(r.Context(), streamWallClock)
	defer cancel()

	body, err := s.agent.QueryStream(ctx, req.Question, req.UserID)
	if err != nil {
		s.fail(w, r, err) // 上游没开流：照常走 JSON 错误响应
		return
	}
	defer body.Close()

	res := relayEvents(ctx, w, body, audit.TraceID(r.Context()))
	s.auditStream(r, res)
}

func (s *Server) streamResume(w http.ResponseWriter, r *http.Request, threadID string, req resumeRequest) {
	ctx, cancel := context.WithTimeout(r.Context(), streamWallClock)
	defer cancel()

	body, err := s.agent.ResumeStream(ctx, threadID, req.Answer, req.UserID)
	if err != nil {
		s.fail(w, r, err)
		return
	}
	defer body.Close()

	res := relayEvents(ctx, w, body, audit.TraceID(r.Context()))
	s.auditStream(r, res)
}

// auditStream 把流的结局写进审计。HTTP 状态已在开流时定为 200，
// 但审计里的 status 反映的是业务终态，便于统计成功率。
func (s *Server) auditStream(r *http.Request, res streamResult) {
	status := res.status
	if status == "" {
		status = "http_error"
	}
	audit.SetEntryStatus(r.Context(), status, res.httpStatus, res.errorCode)
	audit.SetUsage(r.Context(), res.threadID, res.promptTokens, res.outputTokens, res.totalTokens, res.llmCalls)
}

func (s *Server) handleSnapshot(w http.ResponseWriter, r *http.Request) {
	threadID := r.PathValue("thread_id")
	out, err := s.agent.Snapshot(r.Context(), threadID)
	if err != nil {
		s.fail(w, r, err)
		return
	}
	// 对账响应与 /query 的 JSON 形状一致，前端可复用 normalizeResponse。
	status, _ := out["status"].(string)
	audit.SetEntryStatus(r.Context(), status, http.StatusOK, "")
	if id, ok := out["thread_id"].(string); ok {
		audit.SetUsage(r.Context(), id, 0, 0, 0, 0)
	}
	writeJSON(w, http.StatusOK, out)
}

// respond 把上游结果裁剪后写给前端。
//
// status 语义由 Agent 决定（completed / need_clarification / failed），
// 三者都是「正常业务结果」，HTTP 统一 200 —— 前端按 status 分支，
// 不要把 need_clarification 写成 4xx，否则前端要把「需要追问」当异常处理。
func (s *Server) respond(w http.ResponseWriter, r *http.Request, out *agentclient.QueryResponse) {
	audit.SetEntryStatus(r.Context(), out.Status, http.StatusOK, deref(out.ErrorCode))
	audit.SetUsage(r.Context(), out.ThreadID,
		out.Usage.PromptTokens, out.Usage.CompletionTokens, out.Usage.TotalTokens, out.Usage.LLMCalls)

	resp := PublicQueryResponse{
		ThreadID:  out.ThreadID,
		Status:    out.Status,
		Answer:    out.FinalAnswer,
		Metrics:   nonNil(out.Metrics),
		Warnings:  nonNil(out.Warnings),
		TraceURL:  out.TraceURL,
		RequestID: audit.TraceID(r.Context()),
	}
	if out.Clarification != nil {
		resp.Clarify = &ClarifyBlock{
			Question: out.Clarification.Question,
			Options:  out.Clarification.Options,
			Round:    out.Clarification.Round,
		}
	}
	writeJSON(w, http.StatusOK, resp)
}

// fail 把上游错误映射成对前端稳定的错误码。
func (s *Server) fail(w http.ResponseWriter, r *http.Request, err error) {
	var apiErr *agentclient.APIError
	switch {
	case errors.As(err, &apiErr):
		// 404 thread_not_found / 409 not_awaiting_clarification 原样透传，
		// 这几个码是前端分支逻辑依赖的契约。
		audit.SetEntryStatus(r.Context(), "http_error", apiErr.StatusCode, apiErr.Code)
		writeError(w, apiErr.StatusCode, apiErr.Code, apiErr.Message)
	default:
		audit.SetEntryStatus(r.Context(), "http_error", http.StatusBadGateway, "agent_unreachable")
		writeError(w, http.StatusBadGateway, "agent_unreachable", err.Error())
	}
}

func decodeJSON(w http.ResponseWriter, r *http.Request, out any) error {
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20))
	dec.DisallowUnknownFields()
	if err := dec.Decode(out); err != nil {
		return err
	}
	if dec.More() {
		return errors.New("请求体只能是一个 JSON 对象")
	}
	return nil
}

func writeJSON(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}

func writeError(w http.ResponseWriter, status int, code, msg string) {
	writeJSON(w, status, map[string]any{"error": map[string]string{"code": code, "message": msg}})
}

func nonNil(v []any) []any {
	if v == nil {
		return []any{}
	}
	return v
}

func deref(s *string) string {
	if s == nil {
		return ""
	}
	return *s
}
