// Package audit：每请求一行 JSON 审计日志。
//
// 「谁、问了什么、token 消耗、耗时、是否成功」—— 交接文档 §3.3 第 4 项。
// 输出到 stdout（结构化 slog），部署时由采集侧落盘；不写本地文件，
// 避免在容器里和日志采集打架。
package audit

import (
	"context"
	"crypto/sha256"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"os"
	"time"
)

type Logger struct {
	logger *slog.Logger
}

func New(w io.Writer) *Logger {
	if w == nil {
		w = os.Stdout
	}
	h := slog.NewJSONHandler(w, &slog.HandlerOptions{Level: slog.LevelInfo})
	return &Logger{logger: slog.New(h)}
}

// Entry 是一次请求的审计记录，字段名保持短而稳定，便于后续入库。
type Entry struct {
	TraceID      string
	Method       string
	Path         string
	APIKeyID     string
	Question     string // 原文，可能含业务信息，落审计而非响应
	Status       string // completed | need_clarification | failed | http_error
	HTTPStatus   int
	ErrorCode    string
	ThreadID     string
	LatencyMS    int64
	PromptTokens int
	OutputTokens int
	TotalTokens  int
	LLMCalls     int
}

func (l *Logger) Write(e Entry) {
	attrs := []slog.Attr{
		slog.String("trace_id", e.TraceID),
		slog.String("method", e.Method),
		slog.String("path", e.Path),
		slog.String("api_key", e.APIKeyID),
		slog.Int("http_status", e.HTTPStatus),
		slog.String("status", e.Status),
		slog.Int64("latency_ms", e.LatencyMS),
		slog.Int("total_tokens", e.TotalTokens),
		slog.Int("llm_calls", e.LLMCalls),
	}
	if e.Question != "" {
		attrs = append(attrs, slog.String("question", Truncate(e.Question, 200)))
	}
	if e.ErrorCode != "" {
		attrs = append(attrs, slog.String("error_code", e.ErrorCode))
	}
	if e.ThreadID != "" {
		attrs = append(attrs, slog.String("thread_id", e.ThreadID))
	}
	l.logger.LogAttrs(context.Background(), slog.LevelInfo, "request", attrs...)
}

// Middleware 负责三件事：生成/透传 trace_id、包一层捕获状态码的 ResponseWriter、
// 请求结束后写一行审计。业务 handler 通过 SetEntryStatus 补状态与 token。
type Middleware struct {
	log *Logger
}

func NewMiddleware(log *Logger) *Middleware { return &Middleware{log: log} }

type traceKey struct{}
type traceParentKey struct{}
type entryKey struct{}

func TraceID(ctx context.Context) string {
	s, _ := ctx.Value(traceKey{}).(string)
	return s
}

// TraceParent 返回本次请求的 W3C traceparent，供上游 Agent 关联 trace。
func TraceParent(ctx context.Context) string {
	s, _ := ctx.Value(traceParentKey{}).(string)
	return s
}

func EntryFrom(ctx context.Context) *Entry {
	e, _ := ctx.Value(entryKey{}).(*Entry)
	return e
}

type statusWriter struct {
	http.ResponseWriter
	status int
}

func (w *statusWriter) WriteHeader(code int) {
	w.status = code
	w.ResponseWriter.WriteHeader(code)
}

func (w *statusWriter) Write(b []byte) (int, error) {
	if w.status == 0 {
		w.status = http.StatusOK
	}
	return w.ResponseWriter.Write(b)
}

// Unwrap 让 http.ResponseController 能拿到底层 writer（Flush 等）。
func (w *statusWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }

func (m *Middleware) Wrap(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()

		traceID := r.Header.Get("X-Request-Id")
		if traceID == "" {
			traceID = newTraceID(start)
		}
		w.Header().Set("X-Request-Id", traceID)

		entry := &Entry{
			TraceID: traceID,
			Method:  r.Method,
			Path:    r.URL.Path,
		}
		// W3C traceparent：入站带了就沿用（分布式追踪续链），否则用 trace_id
		// 派生一个，保证 Gateway 审计行 ↔ Agent / Langfuse trace 可关联。
		traceParent := r.Header.Get("traceparent")
		if traceParent == "" {
			traceParent = newTraceParent(traceID)
		}
		ctx := context.WithValue(r.Context(), traceKey{}, traceID)
		ctx = context.WithValue(ctx, traceParentKey{}, traceParent)
		ctx = context.WithValue(ctx, entryKey{}, entry)

		sw := &statusWriter{ResponseWriter: w}
		next.ServeHTTP(sw, r.WithContext(ctx))

		if k := r.Header.Get("X-API-Key"); k != "" {
			entry.APIKeyID = keyID(k)
		} else {
			entry.APIKeyID = "anonymous"
		}
		if sw.status == 0 {
			sw.status = http.StatusOK
		}
		entry.HTTPStatus = sw.status
		entry.LatencyMS = time.Since(start).Milliseconds()
		if entry.Status == "" {
			entry.Status = "http_error"
		}
		// 鉴权与限流发生在业务 handler 之前，没机会调 SetEntryStatus；
		// 在这里按状态码补上错误码，否则这两类请求的审计行看不出原因。
		if entry.ErrorCode == "" {
			switch sw.status {
			case http.StatusUnauthorized:
				entry.ErrorCode = "unauthorized"
			case http.StatusTooManyRequests:
				entry.ErrorCode = "rate_limited"
			}
		}
		m.log.Write(*entry)
	})
}

// SetEntryStatus 由 handler 在拿到上游结果后调用。
func SetEntryStatus(ctx context.Context, status string, httpStatus int, errCode string) {
	if e := EntryFrom(ctx); e != nil {
		e.Status = status
		e.HTTPStatus = httpStatus
		e.ErrorCode = errCode
	}
}

// SetUsage 记录 token 用量。
func SetUsage(ctx context.Context, threadID string, prompt, output, total, calls int) {
	if e := EntryFrom(ctx); e != nil {
		e.ThreadID = threadID
		e.PromptTokens = prompt
		e.OutputTokens = output
		e.TotalTokens = total
		e.LLMCalls = calls
	}
}

func Truncate(s string, n int) string {
	rs := []rune(s)
	if len(rs) <= n {
		return s
	}
	return string(rs[:n]) + "…"
}

// newTraceID 用纳秒时间 + 进程内计数拼一个短 id，避免引 uuid 依赖。
var traceSeq uint64

func newTraceID(now time.Time) string {
	traceSeq++
	return fmt.Sprintf("%x-%x", now.UnixNano(), traceSeq)
}


// newTraceParent 从 trace_id 派生一个 W3C traceparent：
// 00-<32 hex trace-id>-<16 hex parent-id>-01。同一 trace_id 恒定，便于反查。
func newTraceParent(traceID string) string {
	sum := sha256.Sum256([]byte("trace:" + traceID))
	span := sha256.Sum256([]byte("span:" + traceID))
	// hexEncode 在同包的 keyid.go 里
	return "00-" + hexEncode(sum[:16]) + "-" + hexEncode(span[:8]) + "-01"
}
