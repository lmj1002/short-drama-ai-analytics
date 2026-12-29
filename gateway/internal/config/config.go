// Package config 读取 Gateway 运行配置。
//
// 约定（交接文档 §5）：环境变量 + 一个 .env 加载，不引框架。
// .env 里已有的键不覆盖系统环境变量（与 Python 侧的 load_dotenv(override=False) 一致），
// 这样部署时可以纯用环境变量覆盖。
package config

import (
	"bufio"
	"fmt"
	"os"
	"strconv"
	"strings"
)

type Config struct {
	Addr            string  // 监听地址，默认 :8080
	AgentBaseURL    string  // Python Agent 服务，默认 http://127.0.0.1:8001
	AgentTimeoutSec int     // 单次上游请求超时。Agent 真实调用 8~40s，留足余量
	APIKeys         []string
	RatePerSecond   float64 // 每个 Key 的令牌桶速率
	RateBurst       int
}

// Load 先读 envFile（不存在则跳过），再从环境变量组装配置。
func Load(envFile string) (Config, error) {
	if err := loadDotEnv(envFile); err != nil {
		return Config{}, err
	}

	cfg := Config{
		Addr:            env("GATEWAY_ADDR", ":8080"),
		AgentBaseURL:    env("AGENT_BASE_URL", "http://127.0.0.1:8001"),
		AgentTimeoutSec: intEnv("AGENT_TIMEOUT_SEC", 90),
		RatePerSecond:   floatEnv("RATE_PER_SECOND", 1),
		RateBurst:       intEnv("RATE_BURST", 5),
	}

	raw := env("GATEWAY_API_KEYS", "")
	for _, k := range strings.Split(raw, ",") {
		if k = strings.TrimSpace(k); k != "" {
			cfg.APIKeys = append(cfg.APIKeys, k)
		}
	}
	if len(cfg.APIKeys) == 0 {
		return Config{}, fmt.Errorf("GATEWAY_API_KEYS 为空：至少配置一个 API Key（逗号分隔）")
	}
	return cfg, nil
}

func env(key, fallback string) string {
	if v, ok := os.LookupEnv(key); ok && v != "" {
		return v
	}
	return fallback
}

func intEnv(key string, fallback int) int {
	v, err := strconv.Atoi(env(key, ""))
	if err != nil {
		return fallback
	}
	return v
}

func floatEnv(key string, fallback float64) float64 {
	v, err := strconv.ParseFloat(env(key, ""), 64)
	if err != nil {
		return fallback
	}
	return v
}

// loadDotEnv 解析 KEY=VALUE 行；# 开头为注释。已存在的环境变量不覆盖。
func loadDotEnv(path string) error {
	f, err := os.Open(path)
	if err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		return err
	}
	defer f.Close()

	sc := bufio.NewScanner(f)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		key, val, ok := strings.Cut(line, "=")
		if !ok {
			continue
		}
		key = strings.TrimSpace(key)
		val = strings.Trim(strings.TrimSpace(val), `"'`)
		if _, exists := os.LookupEnv(key); !exists {
			os.Setenv(key, val)
		}
	}
	return sc.Err()
}
