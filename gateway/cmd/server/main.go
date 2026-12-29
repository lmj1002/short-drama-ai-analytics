// Gateway 入口：一个二进制，读环境变量启动。
package main

import (
	"flag"
	"log/slog"
	"net/http"
	"os"
	"time"

	"github.com/song/shortdrama-gateway/internal/agentclient"
	"github.com/song/shortdrama-gateway/internal/api"
	"github.com/song/shortdrama-gateway/internal/audit"
	"github.com/song/shortdrama-gateway/internal/auth"
	"github.com/song/shortdrama-gateway/internal/config"
	"github.com/song/shortdrama-gateway/internal/ratelimit"
)

func main() {
	envFile := flag.String("env", ".env.gateway", "path to env file (optional)")
	flag.Parse()

	cfg, err := config.Load(*envFile)
	if err != nil {
		slog.Error("config load failed", "err", err)
		os.Exit(1)
	}

	agent := agentclient.New(cfg.AgentBaseURL, time.Duration(cfg.AgentTimeoutSec)*time.Second)
	auditLog := audit.New(os.Stdout)

	srv := api.New(agent)
	handler := srv.Routes(
		auth.New(cfg.APIKeys),
		ratelimit.New(cfg.RatePerSecond, cfg.RateBurst),
		audit.NewMiddleware(auditLog),
	)

	httpServer := &http.Server{
		Addr:              cfg.Addr,
		Handler:           handler,
		ReadHeaderTimeout: 5 * time.Second,
		IdleTimeout:       120 * time.Second,
		// 不设 WriteTimeout：单次查询真实调用可达 40s，靠 Agent 侧超时兜底，
		// 这里再卡一道容易在长查询上误杀。
	}

	slog.Info("gateway listening",
		"addr", cfg.Addr,
		"agent", cfg.AgentBaseURL,
		"keys", len(cfg.APIKeys),
		"rate", cfg.RatePerSecond,
		"burst", cfg.RateBurst,
	)

	if err := httpServer.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		slog.Error("server exited", "err", err)
		os.Exit(1)
	}
}
