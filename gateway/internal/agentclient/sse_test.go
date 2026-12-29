package agentclient

import (
	"bufio"
	"io"
	"strings"
	"testing"
)

func readAllEvents(t *testing.T, stream string) []Event {
	t.Helper()
	r := bufio.NewReader(strings.NewReader(stream))
	var out []Event
	for {
		ev, ok, err := ReadEvent(r)
		if err == io.EOF {
			return out
		}
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if ok {
			out = append(out, ev)
		}
	}
}

func TestReadEventBasic(t *testing.T) {
	events := readAllEvents(t, "event: meta\ndata: {\"a\":1}\n\nevent: final\ndata: {}\n\n")
	if len(events) != 2 {
		t.Fatalf("got %d events: %+v", len(events), events)
	}
	if events[0].Name != "meta" || events[0].Data != `{"a":1}` {
		t.Errorf("event 0 = %+v", events[0])
	}
	if events[1].Name != "final" {
		t.Errorf("event 1 = %+v", events[1])
	}
}

func TestReadEventSkipsComments(t *testing.T) {
	// 心跳注释帧不应被当成事件。
	events := readAllEvents(t, ": ping\n\nevent: progress\ndata: {}\n\n")
	if len(events) != 1 || events[0].Name != "progress" {
		t.Fatalf("comments should be skipped, got %+v", events)
	}
}

func TestReadEventMultiLineData(t *testing.T) {
	events := readAllEvents(t, "event: x\ndata: line1\ndata: line2\n\n")
	if len(events) != 1 || events[0].Data != "line1\nline2" {
		t.Fatalf("multi-line data = %+v", events)
	}
}

func TestReadEventDefaultName(t *testing.T) {
	events := readAllEvents(t, "data: plain\n\n")
	if len(events) != 1 || events[0].Name != "message" {
		t.Fatalf("default name = %+v", events)
	}
}

func TestReadEventCRLF(t *testing.T) {
	events := readAllEvents(t, "event: a\r\ndata: 1\r\n\r\n")
	if len(events) != 1 || events[0].Name != "a" || events[0].Data != "1" {
		t.Fatalf("crlf = %+v", events)
	}
}

func TestReadEventTruncatedTailDropped(t *testing.T) {
	// 流在帧中间断开：不完整帧必须丢弃，而不是当成完整事件。
	events := readAllEvents(t, "event: a\ndata: 1\n\nevent: b\ndata: half")
	if len(events) != 1 {
		t.Fatalf("truncated frame should be dropped, got %+v", events)
	}
}

func TestReadEventDropsSpaceAfterColonOnly(t *testing.T) {
	events := readAllEvents(t, "data:  two spaces\n\n")
	if events[0].Data != " two spaces" {
		t.Errorf("only one leading space is stripped, got %q", events[0].Data)
	}
}
