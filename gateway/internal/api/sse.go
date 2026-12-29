// SSE 透传：把上游 Agent 的事件流转给客户端，同时在 final 帧剔除 usage。
package api

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/song/shortdrama-gateway/internal/agentclient"
)

// streamWallClock 是一条 SSE 连接的总时长上限。
// 正常查询 8~40s，留 5 分钟余量；到点发 error 帧并关闭，避免挂死的连接占资源。
// var 而非 const：单测要把它调小来验证超时路径。
var streamWallClock = 5 * time.Minute

// abortStream 区分流被终止的两种原因：
//   - ctx 超时（网关墙钟到点）→ http_error / stream_wall_clock，补一帧 error；
//   - ctx 被取消（客户端断开）→ client_disconnected，客户端已经走了，写帧也无意义。
func abortStream(ctx context.Context, w http.ResponseWriter, rc *http.ResponseController, res *streamResult) streamResult {
	if errors.Is(ctx.Err(), context.DeadlineExceeded) {
		res.status = "http_error"
		res.errorCode = "stream_wall_clock"
		writeFrame(w, rc, "error", map[string]string{"code": "stream_wall_clock", "message": "流超过网关墙钟上限，已关闭"})
		return *res
	}
	res.clientClosed = true
	res.status = "client_disconnected"
	return *res
}

// wantsSSE 与 Python 侧保持同一判断：Accept 里包含 text/event-stream 即开流。
func wantsSSE(r *http.Request) bool {
	for _, part := range strings.Split(r.Header.Get("Accept"), ",") {
		media := strings.TrimSpace(strings.SplitN(part, ";", 2)[0])
		if strings.EqualFold(media, "text/event-stream") {
			return true
		}
	}
	return false
}

// streamResult 汇总一帧流转发的结局，交给调用方写审计。
type streamResult struct {
	status       string // completed | need_clarification | failed | http_error | client_disconnected
	httpStatus   int
	errorCode    string
	threadID     string
	promptTokens int
	outputTokens int
	totalTokens  int
	llmCalls     int
	clientClosed bool
	terminal     bool // 是否收到了终态帧（clarification / final / error）
}

// relayEvents 从上游读帧、改写、写回、flush。
//
// 约定：调用前不得写过响应头。本函数自己写 SSE 头。
// requestID 会注入 final 帧 —— JSON 路径由 respond() 补，SSE 路径在
// relayEvents 里补，两边一致。
func relayEvents(ctx context.Context, w http.ResponseWriter, body io.Reader, requestID string) streamResult {
	res := streamResult{httpStatus: http.StatusOK}
	rc := http.NewResponseController(w)
	br := bufio.NewReader(body)

	w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("X-Accel-Buffering", "no")
	w.Header().Set("Connection", "keep-alive")
	w.WriteHeader(http.StatusOK)
	_ = rc.Flush()

	for {
		if ctx.Err() != nil {
			return abortStream(ctx, w, rc, &res)
		}
		ev, ok, err := agentclient.ReadEvent(br)
		if err != nil {
			if errors.Is(err, io.EOF) {
				// 上游正常结束但没发终态帧：异常收尾，补一帧 error。
				if !res.terminal {
					res.status = "http_error"
					res.errorCode = "stream_interrupted"
					writeFrame(w, rc, "error", map[string]string{"code": "stream_interrupted", "message": "上游未返回终态即结束"})
				}
				return res
			}
			if ctx.Err() != nil {
				return abortStream(ctx, w, rc, &res)
			}
			// 上游中途断开：补一帧 error，让客户端分得清「跑完了」和「挂了」。
			res.status = "http_error"
			res.errorCode = "stream_interrupted"
			writeFrame(w, rc, "error", map[string]string{"code": "stream_interrupted", "message": "上游连接中断"})
			return res
		}
		if !ok {
			continue
		}

		switch ev.Name {
		case "meta":
			var m struct {
				ThreadID string `json:"thread_id"`
			}
			_ = json.Unmarshal([]byte(ev.Data), &m)
			res.threadID = m.ThreadID
			writeFrame(w, rc, ev.Name, json.RawMessage(ev.Data))

		case "progress":
			writeFrame(w, rc, ev.Name, json.RawMessage(ev.Data))

		case "clarification":
			res.status = "need_clarification"
			res.terminal = true
			var c struct {
				ThreadID string  `json:"thread_id"`
				Usage    usageTF `json:"usage"`
			}
			_ = json.Unmarshal([]byte(ev.Data), &c)
			if c.ThreadID != "" {
				res.threadID = c.ThreadID
			}
			// 澄清这一轮也调了 LLM：把 token 记进审计（同样先剥离再做给客户端）。
			res.promptTokens = c.Usage.PromptTokens
			res.outputTokens = c.Usage.CompletionTokens
			res.totalTokens = c.Usage.TotalTokens
			res.llmCalls = c.Usage.LLMCalls
			writeFrame(w, rc, ev.Name, stripUsage(ev.Data))

		case "final":
			res.terminal = true
			res.status = "completed"
			var f finalFrame
			if json.Unmarshal([]byte(ev.Data), &f) == nil {
				if f.Status != "" {
					res.status = f.Status
				}
				res.errorCode = f.ErrorCode
				res.promptTokens = f.Usage.PromptTokens
				res.outputTokens = f.Usage.CompletionTokens
				res.totalTokens = f.Usage.TotalTokens
				res.llmCalls = f.Usage.LLMCalls
			}
			writeFrame(w, rc, ev.Name, injectRequestID(stripUsage(ev.Data), requestID))

		case "error":
			res.status = "http_error"
			res.terminal = true
			var e struct {
				Code string `json:"code"`
			}
			_ = json.Unmarshal([]byte(ev.Data), &e)
			res.errorCode = e.Code
			writeFrame(w, rc, "error", injectRequestID(json.RawMessage(ev.Data), requestID))

		default:
			// 未知事件名：原样转发，不影响审计判定。
			writeFrame(w, rc, ev.Name, json.RawMessage(ev.Data))
		}
	}
}

// usageTF 是流里各终态帧可能携带的 token 用量。
type usageTF struct {
	LLMCalls         int `json:"llm_calls"`
	PromptTokens     int `json:"prompt_tokens"`
	CompletionTokens int `json:"completion_tokens"`
	TotalTokens      int `json:"total_tokens"`
}

// finalFrame 是 final 帧里 Gateway 关心的字段。usage 用它识别后剥离，
// 只写进审计，不转发给客户端。
type finalFrame struct {
	ThreadID  string  `json:"thread_id"`
	Status    string  `json:"status"`
	ErrorCode string  `json:"error_code"`
	Usage     usageTF `json:"usage"`
}

// stripUsage 从 final 帧 JSON 里删除 usage 字段。
// 解析失败时原样返回 —— 宁可多给一个字段，也不能把整帧吞掉。
func stripUsage(data string) json.RawMessage {
	var m map[string]json.RawMessage
	if err := json.Unmarshal([]byte(data), &m); err != nil {
		return json.RawMessage(data)
	}
	if _, ok := m["usage"]; !ok {
		return json.RawMessage(data)
	}
	delete(m, "usage")
	out, err := json.Marshal(m)
	if err != nil {
		return json.RawMessage(data)
	}
	return out
}

// injectRequestID 把网关 trace_id 写进 final/error 帧的 request_id。
// JSON 路径是 handler 自己拼的响应，SSE 路径要手动补 —— 否则前端页脚
// 显示 `request: —`，与整包 JSON 行为不一致。
func injectRequestID(data json.RawMessage, requestID string) json.RawMessage {
	if requestID == "" {
		return data
	}
	var m map[string]json.RawMessage
	if err := json.Unmarshal(data, &m); err != nil {
		return data // 不是对象就原样放过，不吞帧
	}
	id, _ := json.Marshal(requestID)
	m["request_id"] = id
	out, err := json.Marshal(m)
	if err != nil {
		return data
	}
	return out
}

func writeFrame(w http.ResponseWriter, rc *http.ResponseController, name string, data interface{}) {
	var payload []byte
	switch v := data.(type) {
	case json.RawMessage:
		payload = v
	case []byte:
		payload = v
	default:
		payload, _ = json.Marshal(v)
	}
	if _, err := fmt.Fprintf(w, "event: %s\ndata: %s\n\n", name, payload); err != nil {
		return
	}
	_ = rc.Flush()
}
