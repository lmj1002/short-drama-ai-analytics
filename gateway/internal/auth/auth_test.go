package auth

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestWrap(t *testing.T) {
	mw := New([]string{"k1", "k2"})
	h := mw.Wrap(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if p := FromContext(r.Context()); p.APIKeyID == "" {
			t.Error("principal missing in context")
		}
		w.WriteHeader(http.StatusNoContent)
	}))

	cases := []struct {
		key  string
		want int
	}{
		{"k1", http.StatusNoContent},
		{"k2", http.StatusNoContent},
		{"", http.StatusUnauthorized},
		{"k3", http.StatusUnauthorized},
		{"k", http.StatusUnauthorized}, // 前缀不算
	}
	for _, c := range cases {
		req := httptest.NewRequest(http.MethodPost, "/api/v1/query", nil)
		if c.key != "" {
			req.Header.Set("X-API-Key", c.key)
		}
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != c.want {
			t.Errorf("key %q: got %d want %d", c.key, rec.Code, c.want)
		}
	}
}

func TestPrincipalDiffersPerKey(t *testing.T) {
	if KeyID("k1") == KeyID("k2") {
		t.Fatal("different keys must map to different ids")
	}
	if len(KeyID("k1")) != 12 {
		t.Fatalf("key id should be 12 chars, got %q", KeyID("k1"))
	}
}
