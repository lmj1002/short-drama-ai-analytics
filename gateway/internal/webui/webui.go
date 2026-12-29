// Package webui serves the workbench embedded in the gateway binary.
// No separate web server, frontend build step, or public API key is needed.
package webui

import (
	"embed"
	"net/http"
)

//go:embed assets/index.html assets/styles.css assets/app.js assets/core.mjs
var files embed.FS

// Register exposes only the page and its explicitly listed assets.
// API authentication remains the responsibility of the API router.
func Register(mux *http.ServeMux) {
	mux.HandleFunc("GET /{$}", func(w http.ResponseWriter, r *http.Request) {
		serve(w, r, "index.html", "text/html; charset=utf-8")
	})
	mux.HandleFunc("GET /assets/{file}", func(w http.ResponseWriter, r *http.Request) {
		switch name := r.PathValue("file"); name {
		case "styles.css":
			serve(w, r, name, "text/css; charset=utf-8")
		case "app.js", "core.mjs":
			serve(w, r, name, "text/javascript; charset=utf-8")
		default:
			http.NotFound(w, r)
		}
	})
}

func serve(w http.ResponseWriter, r *http.Request, name, contentType string) {
	data, err := files.ReadFile("assets/" + name)
	if err != nil {
		http.NotFound(w, r)
		return
	}
	w.Header().Set("Content-Type", contentType)
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Referrer-Policy", "no-referrer")
	w.Header().Set("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
	_, _ = w.Write(data)
}
