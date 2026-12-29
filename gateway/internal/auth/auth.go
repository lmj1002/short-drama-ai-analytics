// Package auth：API Key 鉴权。
//
// 只做 Header 校验（交接文档 §3.3：先做最简单的 API Key，不做 OAuth）。
// 用常量时间比较，避免按字节短路泄漏 key 前缀。
package auth

import (
	"crypto/subtle"
	"net/http"
)

type Middleware struct {
	keys map[string]struct{}
}

func New(keys []string) *Middleware {
	set := make(map[string]struct{}, len(keys))
	for _, k := range keys {
		set[k] = struct{}{}
	}
	return &Middleware{keys: set}
}

// Principal 是鉴权后写入 context 的身份；审计日志用它记「谁」。
type Principal struct {
	APIKeyID string // 只存 key 的短哈希，不落明文
}

// Valid 用常量时间比较所有 key（数量很小，线性扫描即可）。
func (m *Middleware) Valid(presented string) bool {
	ok := false
	for k := range m.keys {
		if subtle.ConstantTimeCompare([]byte(k), []byte(presented)) == 1 {
			ok = true
		}
	}
	return ok
}

func (m *Middleware) Wrap(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		key := r.Header.Get("X-API-Key")
		if !m.Valid(key) {
			w.Header().Set("WWW-Authenticate", `ApiKey realm="gateway"`)
			writeJSON(w, http.StatusUnauthorized, map[string]any{
				"error": map[string]string{"code": "unauthorized", "message": "缺少或无效的 X-API-Key"},
			})
			return
		}
		ctx := WithPrincipal(r.Context(), Principal{APIKeyID: KeyID(key)})
		next.ServeHTTP(w, r.WithContext(ctx))
	})
}

// KeyID 返回 key 的短哈希前缀，用于审计与限流分桶，不泄漏明文。
func KeyID(key string) string {
	sum := sha256Hex(key)
	return sum[:12]
}
