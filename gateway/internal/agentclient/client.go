// Package agentclient 调 Python Agent 服务的 HTTP 客户端。
//
// 只做「转发 + 类型化」，不在 Gateway 里重新解释 Agent 的语义：
// status / clarification / metrics 等字段原样透传，审计需要的 usage
// 单独保留，响应给前端时再剔除。
package agentclient

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"time"

	"github.com/song/shortdrama-gateway/internal/audit"
)

// Usage 是 Agent 返回的 token 用量（一次请求内所有 LLM 调用的合计）。
type Usage struct {
	LLMCalls         int `json:"llm_calls"`
	PromptTokens     int `json:"prompt_tokens"`
	CompletionTokens int `json:"completion_tokens"`
	TotalTokens      int `json:"total_tokens"`
}

// QueryResponse 对应 Agent 的 /api/v1/query 与 /resume 响应。
type QueryResponse struct {
	ThreadID      string         `json:"thread_id"`
	Status        string         `json:"status"` // completed | need_clarification | failed
	FinalAnswer   *string        `json:"final_answer"`
	Clarification *Clarification `json:"clarification"`
	Metrics       []any          `json:"metrics"`
	Warnings      []any          `json:"warnings"`
	ClarificationRound int       `json:"clarification_round"`
	SQLRetryCount      int       `json:"sql_retry_count"`
	ErrorCode     *string        `json:"error_code"`
	TraceURL      *string        `json:"trace_url"`
	Usage         Usage          `json:"usage"`
}

type Clarification struct {
	Question string   `json:"question"`
	Options  []string `json:"options"`
	Round    int      `json:"round"`
}

// HealthResponse 对应 Agent 的 /api/v1/health。
type HealthResponse struct {
	Status     string                 `json:"status"`
	Components map[string]Component   `json:"components"`
	Raw        map[string]any         `json:"-"`
}

type Component struct {
	Status    string `json:"status"`
	Error     string `json:"error,omitempty"`
	LatencyMS int    `json:"latency_ms,omitempty"`
	Database  string `json:"database,omitempty"`
	Name      string `json:"name,omitempty"`
	Kind      string `json:"kind,omitempty"`
	AnchorDate string `json:"anchor_date,omitempty"`
}

// APIError 是 Agent 返回的结构化错误（4xx/5xx 时生成）。
type APIError struct {
	StatusCode int
	Code       string
	Message    string
}

func (e *APIError) Error() string {
	return fmt.Sprintf("agent returned %d %s: %s", e.StatusCode, e.Code, e.Message)
}

type Client struct {
	baseURL  string
	http     *http.Client
	stream   *http.Client
}

// StreamResponseHeaderTimeout 是流式请求「连上并拿到响应头」的上限。
// var 而非 const：单测要把它调小来验证 stalled upstream 不会挂死。
var StreamResponseHeaderTimeout = 15 * time.Second

func New(baseURL string, timeout time.Duration) *Client {
	return &Client{
		baseURL: baseURL,
		http:    &http.Client{Timeout: timeout},
		// ★ 流式请求必须单独一个客户端：`http.Client.Timeout` 覆盖到响应体读完，
		// 对 SSE 等于「整条流最多活 timeout 秒」，超时后连接被硬切。
		// 这里只限制「连上并拿到响应头」的时间，body 交给上下文与墙钟上限管。
		stream: &http.Client{
			Transport: &http.Transport{
				ResponseHeaderTimeout: StreamResponseHeaderTimeout,
				IdleConnTimeout:       90 * time.Second,
			},
			// 不设 Timeout。
		},
	}
}


// applyTraceHeaders 把 Gateway 的关联 ID 带给上游 Agent：
//   - traceparent：W3C 标准，Python 侧写进 Langfuse trace metadata；
//   - X-Request-Id：与审计行的 trace_id 同一个值，排障时可直接 grep。
func applyTraceHeaders(ctx context.Context, req *http.Request) {
	if tp := audit.TraceParent(ctx); tp != "" {
		req.Header.Set("traceparent", tp)
	}
	if id := audit.TraceID(ctx); id != "" {
		req.Header.Set("X-Request-Id", id)
	}
}

type errorBody struct {
	Error struct {
		Code    string `json:"code"`
		Message string `json:"message"`
	} `json:"error"`
}

func (c *Client) post(ctx context.Context, path string, payload any, out any) error {
	body, err := json.Marshal(payload)
	if err != nil {
		return err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.baseURL+path, bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	applyTraceHeaders(ctx, req)

	resp, err := c.http.Do(req)
	if err != nil {
		return fmt.Errorf("agent unreachable: %w", err)
	}
	defer resp.Body.Close()

	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		return err
	}
	if resp.StatusCode >= 400 {
		var eb errorBody
		_ = json.Unmarshal(raw, &eb)
		if eb.Error.Code == "" {
			eb.Error.Code = "agent_error"
			eb.Error.Message = string(raw)
		}
		return &APIError{StatusCode: resp.StatusCode, Code: eb.Error.Code, Message: eb.Error.Message}
	}
	return json.Unmarshal(raw, out)
}

func (c *Client) Query(ctx context.Context, question, userID string) (*QueryResponse, error) {
	var out QueryResponse
	err := c.post(ctx, "/api/v1/query", map[string]string{
		"question": question,
		"user_id":  userID,
	}, &out)
	return &out, err
}

func (c *Client) Resume(ctx context.Context, threadID, answer, userID string) (*QueryResponse, error) {
	var out QueryResponse
	err := c.post(ctx, "/api/v1/query/"+threadID+"/resume", map[string]string{
		"answer":  answer,
		"user_id": userID,
	}, &out)
	return &out, err
}

func (c *Client) Health(ctx context.Context) (*HealthResponse, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.baseURL+"/api/v1/health", nil)
	if err != nil {
		return nil, err
	}
	applyTraceHeaders(ctx, req)
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("agent unreachable: %w", err)
	}
	defer resp.Body.Close()

	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		return nil, err
	}

	// Agent 在 degraded 时回 503，但 body 结构一样 —— 要解析而不是当错误丢掉，
	// 否则 Gateway 的 /health 永远只会说「upstream down」。
	var out HealthResponse
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil, fmt.Errorf("agent health unparseable (status %d): %w", resp.StatusCode, err)
	}
	_ = json.Unmarshal(raw, &out.Raw)
	return &out, nil
}

// Snapshot 读某个 thread 的最后快照（GET /api/v1/query/{thread_id}），
// 用于 SSE 断线后的对账。
func (c *Client) Snapshot(ctx context.Context, threadID string) (map[string]any, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.baseURL+"/api/v1/query/"+threadID, nil)
	if err != nil {
		return nil, err
	}
	applyTraceHeaders(ctx, req)
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("agent unreachable: %w", err)
	}
	defer resp.Body.Close()

	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode >= 400 {
		var eb errorBody
		_ = json.Unmarshal(raw, &eb)
		if eb.Error.Code == "" {
			eb.Error.Code = "agent_error"
			eb.Error.Message = string(raw)
		}
		return nil, &APIError{StatusCode: resp.StatusCode, Code: eb.Error.Code, Message: eb.Error.Message}
	}
	var out map[string]any
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil, err
	}
	return out, nil
}

// Stream 打开一个 SSE 流。调用方负责 Close。
//
// 返回的 Response 只有在状态码 < 400 时才保证是事件流；4xx/5xx 时上游
// 返回普通 JSON 错误体，这里读出来转成 APIError —— 与 post() 的语义一致，
// 这样「resume 已结束的 thread」在 SSE 模式下仍然是标准 409。
func (c *Client) Stream(ctx context.Context, path string, payload any, accept string) (io.ReadCloser, error) {
	body, err := json.Marshal(payload)
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.baseURL+path, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", accept)
	applyTraceHeaders(ctx, req)

	resp, err := c.stream.Do(req)
	if err != nil {
		return nil, fmt.Errorf("agent unreachable: %w", err)
	}
	if resp.StatusCode >= 400 {
		defer resp.Body.Close()
		raw, _ := io.ReadAll(resp.Body)
		var eb errorBody
		_ = json.Unmarshal(raw, &eb)
		if eb.Error.Code == "" {
			eb.Error.Code = "agent_error"
			eb.Error.Message = string(raw)
		}
		return nil, &APIError{StatusCode: resp.StatusCode, Code: eb.Error.Code, Message: eb.Error.Message}
	}
	return resp.Body, nil
}

func (c *Client) QueryStream(ctx context.Context, question, userID string) (io.ReadCloser, error) {
	return c.Stream(ctx, "/api/v1/query", map[string]string{
		"question": question,
		"user_id":  userID,
	}, "text/event-stream")
}

func (c *Client) ResumeStream(ctx context.Context, threadID, answer, userID string) (io.ReadCloser, error) {
	return c.Stream(ctx, "/api/v1/query/"+threadID+"/resume", map[string]string{
		"answer":  answer,
		"user_id": userID,
	}, "text/event-stream")
}
