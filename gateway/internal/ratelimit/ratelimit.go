// Package ratelimit：按 API Key 的令牌桶限流。
//
// 只用标准库：map + mutex，每个 key 一个桶，惰性补充（请求到达时按流逝时间加令牌），
// 不跑后台 goroutine —— 这个规模没必要，也少一处需要关停的东西。
package ratelimit

import (
	"encoding/json"
	"net/http"
	"strconv"
	"sync"
	"time"

	"github.com/song/shortdrama-gateway/internal/auth"
)

type bucket struct {
	tokens float64
	last   time.Time
}

type Limiter struct {
	mu      sync.Mutex
	buckets map[string]*bucket
	rate    float64 // 每秒补充的令牌数
	burst   float64 // 桶容量
	now     func() time.Time
}

func New(ratePerSecond float64, burst int) *Limiter {
	return &Limiter{
		buckets: make(map[string]*bucket),
		rate:    ratePerSecond,
		burst:   float64(burst),
		now:     time.Now,
	}
}

// Allow 按 keyID 取一个令牌；桶惰性补充，最长只补到 burst。
func (l *Limiter) Allow(keyID string) bool {
	l.mu.Lock()
	defer l.mu.Unlock()

	now := l.now()
	b, ok := l.buckets[keyID]
	if !ok {
		b = &bucket{tokens: l.burst, last: now}
		l.buckets[keyID] = b
	} else {
		elapsed := now.Sub(b.last).Seconds()
		if elapsed > 0 {
			b.tokens = minFloat(l.burst, b.tokens+elapsed*l.rate)
			b.last = now
		}
	}

	if b.tokens < 1 {
		return false
	}
	b.tokens--
	return true
}

// retryAfter 估算桶补满一个令牌需要的时间（面向 Retry-After 头）。
func (l *Limiter) retryAfter() int {
	if l.rate <= 0 {
		return 60
	}
	return int(1/l.rate) + 1
}

func (l *Limiter) Wrap(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		p := auth.FromContext(r.Context())
		if !l.Allow(p.APIKeyID) {
			w.Header().Set("Retry-After", strconv.Itoa(l.retryAfter()))
			w.Header().Set("Content-Type", "application/json; charset=utf-8")
			w.WriteHeader(http.StatusTooManyRequests)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"error": map[string]string{"code": "rate_limited", "message": "请求过于频繁，请稍后重试"},
			})
			return
		}
		next.ServeHTTP(w, r)
	})
}

func minFloat(a, b float64) float64 {
	if a < b {
		return a
	}
	return b
}
