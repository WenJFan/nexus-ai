// Nexus gateway: HTTP/JSON front door for the Python inference engine (gRPC).
//
// Responsibilities kept out of the Python service:
//   - per-client rate limiting (token bucket per IP)
//   - input validation and request size limits
//   - request IDs propagated to the engine as gRPC metadata
//   - deadlines, and mapping gRPC status codes to HTTP status codes
//   - health endpoint backed by the standard gRPC health service
package main

import (
	"context"
	"errors"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"

	"go.uber.org/zap"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"
	healthpb "google.golang.org/grpc/health/grpc_health_v1"

	"nexus-backend/nexus"
)

// Config is read from the environment; see loadConfig for defaults.
type Config struct {
	Addr           string
	EngineURL      string
	Timeout        time.Duration
	RatePerSecond  float64
	RateBurst      int
	TrustedProxies []string
}

func getenv(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}

func loadConfig() Config {
	rps, err := strconv.ParseFloat(getenv("RATE_LIMIT_RPS", "2"), 64)
	if err != nil || rps <= 0 {
		rps = 2
	}
	burst, err := strconv.Atoi(getenv("RATE_LIMIT_BURST", "5"))
	if err != nil || burst <= 0 {
		burst = 5
	}
	timeout, err := time.ParseDuration(getenv("REQUEST_TIMEOUT", "90s"))
	if err != nil || timeout <= 0 {
		timeout = 90 * time.Second
	}
	var proxies []string
	for _, p := range strings.Split(os.Getenv("TRUSTED_PROXIES"), ",") {
		if p = strings.TrimSpace(p); p != "" {
			proxies = append(proxies, p)
		}
	}
	return Config{
		TrustedProxies: proxies,
		Addr:           getenv("GATEWAY_ADDR", ":8080"),
		EngineURL:      getenv("AI_ENGINE_URL", "localhost:50051"),
		Timeout:        timeout,
		RatePerSecond:  rps,
		RateBurst:      burst,
	}
}

func main() {
	InitLogger()
	defer Logger.Sync()
	cfg := loadConfig()

	// grpc.NewClient connects lazily and reconnects on its own; one client is shared by all requests.
	conn, err := grpc.NewClient(cfg.EngineURL, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		Logger.Fatal("invalid engine address", zap.String("engine", cfg.EngineURL), zap.Error(err))
	}
	defer conn.Close()

	limiter := NewIPRateLimiter(cfg.RatePerSecond, cfg.RateBurst, 10*time.Minute)
	stopJanitor := limiter.StartJanitor(time.Minute)
	defer stopJanitor()

	router := NewRouter(nexus.NewInferenceServiceClient(conn), healthpb.NewHealthClient(conn), limiter, cfg)
	srv := &http.Server{
		Addr:              cfg.Addr,
		Handler:           router,
		ReadHeaderTimeout: 5 * time.Second,
		WriteTimeout:      cfg.Timeout + 5*time.Second,
	}

	go func() {
		Logger.Info("gateway listening", zap.String("addr", cfg.Addr), zap.String("engine", cfg.EngineURL),
			zap.Float64("rate_rps", cfg.RatePerSecond), zap.Int("rate_burst", cfg.RateBurst),
			zap.Duration("timeout", cfg.Timeout))
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			Logger.Fatal("server error", zap.Error(err))
		}
	}()

	// Graceful shutdown: stop accepting, let in-flight requests finish.
	quit := make(chan os.Signal, 1)
	signal.Notify(quit, syscall.SIGINT, syscall.SIGTERM)
	<-quit
	Logger.Info("shutting down")
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if err := srv.Shutdown(ctx); err != nil {
		Logger.Error("shutdown error", zap.Error(err))
	}
}
