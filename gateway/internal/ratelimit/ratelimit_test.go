package ratelimit

import (
	"testing"
	"time"
)

func TestBurstThenRefill(t *testing.T) {
	now := time.Unix(0, 0)
	l := New(1, 3) // 1 req/s，桶容量 3
	l.now = func() time.Time { return now }

	for i := 0; i < 3; i++ {
		if !l.Allow("k") {
			t.Fatalf("burst request %d should be allowed", i)
		}
	}
	if l.Allow("k") {
		t.Fatal("4th request within the same second should be rejected")
	}

	now = now.Add(time.Second)
	if !l.Allow("k") {
		t.Fatal("one token should have refilled after 1s")
	}
	if l.Allow("k") {
		t.Fatal("only one token should have refilled")
	}
}

func TestBucketsArePerKey(t *testing.T) {
	now := time.Unix(0, 0)
	l := New(1, 1)
	l.now = func() time.Time { return now }

	if !l.Allow("a") {
		t.Fatal("key a first request")
	}
	if !l.Allow("b") {
		t.Fatal("key b should have its own bucket")
	}
	if l.Allow("a") {
		t.Fatal("key a exhausted")
	}
}
