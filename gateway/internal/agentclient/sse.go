// SSE 帧解析 —— 供 Gateway 透传上游 Agent 的事件流。
//
// 之所以要自己解析而不是裸字节转发：Gateway 要
//   1) 在 final 帧里剔除 usage（只进审计），
//   2) 从终态帧里提取 status / thread_id / token 写审计行，
//   3) 中途出错时补一帧 error，而不是让客户端看到一个无声断开的连接。
package agentclient

import (
	"bufio"
	"io"
	"strings"
)

// Event 是一帧 SSE。Data 是**单行**（本项目约定：data 只放单行 JSON），
// 但仍按规范拼接多条 data 行，避免上游将来改动后静默错位。
type Event struct {
	Name string
	Data string
}

// ReadEvent 读一帧。返回 io.EOF 表示流正常结束。
//
// 规则（SSE 规范子集）：
//   - `event: x`  → 事件名；缺省为 "message"
//   - `data: y`   → 拼接负载（多行用 \n 连接）
//   - `:` 开头    → 注释，忽略（心跳）
//   - 空行        → 一帧结束
//
// 纯注释帧（心跳 `: ping`）会被跳过，读到真正的帧才返回。`ok=false` 且
// `err=nil` 不会出现——要么返回一帧，要么返回错误。
func ReadEvent(r *bufio.Reader) (Event, bool, error) {
	var name string
	var data []string
	hasContent := false // 只有 event/data 字段才算「有内容」；注释不算

	for {
		line, err := r.ReadString('\n')
		if err != nil {
			if err == io.EOF && hasContent {
				// 流在帧中间断开：按规范丢弃这个不完整帧。
				return Event{}, false, io.EOF
			}
			return Event{}, false, err
		}
		line = strings.TrimRight(line, "\r\n")

		if line == "" {
			if !hasContent {
				// 纯注释/纯空帧，跳过继续读。
				name, data = "", nil
				continue
			}
			if name == "" {
				name = "message"
			}
			return Event{Name: name, Data: strings.Join(data, "\n")}, true, nil
		}

		if strings.HasPrefix(line, ":") {
			continue // 注释/心跳，不影响当前帧
		}

		field, value, ok := strings.Cut(line, ":")
		if !ok {
			field, value = line, "" // 无冒号：字段名整行，值为空
		}
		value = strings.TrimPrefix(value, " ")

		switch field {
		case "event":
			name = value
			hasContent = true
		case "data":
			data = append(data, value)
			hasContent = true
		default:
			// id / retry / 未知字段：本项目不用，忽略。
		}
	}
}
