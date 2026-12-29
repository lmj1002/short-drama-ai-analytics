package webui

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestEmbeddedWorkbench(t *testing.T) {
	mux := http.NewServeMux()
	Register(mux)
	for _, tt := range []struct {
		path        string
		status      int
		contentType string
		contains    string
	}{
		{"/", 200, "text/html", "Frame · 短剧数据工作台"},
		{"/assets/styles.css", 200, "text/css", "@media"},
		{"/assets/app.js", 200, "text/javascript", `from "./core.mjs"`},
		{"/assets/core.mjs", 200, "text/javascript", "normalizeResponse"},
		{"/assets/", 404, "", ""},
		{"/assets/index.html", 404, "", ""},
		{"/assets/core.test.mjs", 404, "", ""},
		{"/assets/.env.gateway", 404, "", ""},
		{"/.env.gateway", 404, "", ""},
		{"/internal/webui/webui.go", 404, "", ""},
		{"/unknown", 404, "", ""},
	} {
		t.Run(tt.path, func(t *testing.T) {
			rec := httptest.NewRecorder()
			mux.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, tt.path, nil))
			if rec.Code != tt.status {
				t.Fatalf("status=%d, want %d", rec.Code, tt.status)
			}
			if tt.status != http.StatusOK {
				return
			}
			if !strings.Contains(rec.Header().Get("Content-Type"), tt.contentType) {
				t.Errorf("unexpected content type: %s", rec.Header().Get("Content-Type"))
			}
			if !strings.Contains(rec.Body.String(), tt.contains) {
				t.Errorf("body does not contain %q", tt.contains)
			}
			if !strings.Contains(rec.Header().Get("Content-Security-Policy"), "frame-ancestors 'none'") {
				t.Error("missing CSP")
			}
			if rec.Header().Get("X-Content-Type-Options") != "nosniff" {
				t.Error("missing nosniff")
			}
			if rec.Header().Get("Cache-Control") != "no-cache" {
				t.Error("assets must revalidate after binary updates")
			}
		})
	}
}

func TestWorkbenchIsReadOnly(t *testing.T) {
	mux := http.NewServeMux()
	Register(mux)
	for _, path := range []string{"/", "/assets/app.js"} {
		rec := httptest.NewRecorder()
		mux.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, path, nil))
		if rec.Code != http.StatusMethodNotAllowed {
			t.Errorf("POST %s status=%d, want 405", path, rec.Code)
		}
	}
}
