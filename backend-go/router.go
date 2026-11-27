package main

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"net/http"
	"regexp"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
	"google.golang.org/grpc/codes"
	healthpb "google.golang.org/grpc/health/grpc_health_v1"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"

	"nexus-backend/nexus"
)

const (
	maxQuestionChars = 2000
	maxBodyBytes     = 16 << 10
	requestIDHeader  = "X-Request-ID"
)

var (
	stateRe     = regexp.MustCompile(`^[A-Za-z]{2}$`)
	sessionIDRe = regexp.MustCompile(`^[A-Za-z0-9_.:-]{1,64}$`)
	requestIDRe = regexp.MustCompile(`^[A-Za-z0-9_.:-]{1,64}$`)
)

// AskRequest is the JSON body of POST /ask.
type AskRequest struct {
	Question      string `json:"question"`
	SessionID     string `json:"session_id"`
	State         string `json:"state"`
	DateOfService string `json:"date_of_service"`
}

// NewRouter wires the HTTP API. Dependencies are interfaces so tests can use fakes.
func NewRouter(engine nexus.InferenceServiceClient, health healthpb.HealthClient, limiter *IPRateLimiter,
	cfg Config) *gin.Engine {
	gin.SetMode(gin.ReleaseMode)
	r := gin.New()
	// Only trust X-Forwarded-For from configured proxies; otherwise a client could
	// pick a new "IP" per request and bypass the per-client rate limit.
	if err := r.SetTrustedProxies(cfg.TrustedProxies); err != nil {
		Logger.Warn("invalid TRUSTED_PROXIES, trusting none", zap.Error(err))
		_ = r.SetTrustedProxies(nil)
	}
	r.Use(gin.Recovery(), requestID(), accessLog())
	mountUI(r)

	r.GET("/healthz", func(c *gin.Context) {
		ctx, cancel := context.WithTimeout(c.Request.Context(), 2*time.Second)
		defer cancel()
		resp, err := health.Check(ctx, &healthpb.HealthCheckRequest{Service: "nexus.InferenceService"})
		if err != nil || resp.GetStatus() != healthpb.HealthCheckResponse_SERVING {
			c.JSON(http.StatusServiceUnavailable, gin.H{"status": "unavailable", "engine": engineStatus(resp, err)})
			return
		}
		c.JSON(http.StatusOK, gin.H{"status": "ok"})
	})

	r.POST("/ask", rateLimit(limiter), func(c *gin.Context) {
		rid := c.GetString("request_id")
		c.Request.Body = http.MaxBytesReader(c.Writer, c.Request.Body, maxBodyBytes)
		var in AskRequest
		if err := c.ShouldBindJSON(&in); err != nil {
			c.JSON(http.StatusBadRequest, gin.H{"error": "invalid JSON body", "request_id": rid})
			return
		}
		if msg := validate(&in); msg != "" {
			c.JSON(http.StatusBadRequest, gin.H{"error": msg, "request_id": rid})
			return
		}

		ctx, cancel := context.WithTimeout(c.Request.Context(), cfg.Timeout)
		defer cancel()
		ctx = metadata.AppendToOutgoingContext(ctx, "x-request-id", rid)
		start := time.Now()
		resp, err := engine.Predict(ctx, &nexus.InferenceRequest{
			Question:      in.Question,
			SessionId:     in.SessionID,
			State:         strings.ToUpper(in.State),
			DateOfService: in.DateOfService,
			RequestId:     rid,
		})
		if err != nil {
			code, msg := httpError(err)
			Logger.Warn("engine call failed", zap.String("request_id", rid), zap.Error(err), zap.Int("http_status", code))
			c.JSON(code, gin.H{"error": msg, "request_id": rid})
			return
		}
		c.JSON(http.StatusOK, toJSON(resp, rid, time.Since(start)))
	})
	return r
}

func validate(in *AskRequest) string {
	in.Question = strings.TrimSpace(in.Question)
	switch {
	case in.Question == "":
		return "question is required"
	case utf8.RuneCountInString(in.Question) > maxQuestionChars:
		return "question is longer than 2000 characters"
	case in.State != "" && !stateRe.MatchString(in.State):
		return "state must be a two-letter code"
	}
	if in.DateOfService != "" {
		if _, err := time.Parse("2006-01-02", in.DateOfService); err != nil {
			return "date_of_service must be YYYY-MM-DD"
		}
	}
	if in.SessionID == "" {
		in.SessionID = "default"
	} else if !sessionIDRe.MatchString(in.SessionID) {
		return "session_id may contain letters, digits and _.:- (max 64)"
	}
	return ""
}

// httpError maps a gRPC error to an HTTP status and a message that is safe to show.
func httpError(err error) (int, string) {
	st, _ := status.FromError(err)
	switch st.Code() {
	case codes.InvalidArgument:
		return http.StatusBadRequest, st.Message()
	case codes.ResourceExhausted:
		return http.StatusTooManyRequests, st.Message()
	case codes.DeadlineExceeded:
		return http.StatusGatewayTimeout, "the engine did not answer in time"
	case codes.Unavailable:
		return http.StatusServiceUnavailable, "the engine is unavailable"
	case codes.Canceled:
		return 499, "request canceled"
	default:
		return http.StatusBadGateway, "the engine failed to answer"
	}
}

func engineStatus(resp *healthpb.HealthCheckResponse, err error) string {
	if err != nil {
		return status.Code(err).String()
	}
	return resp.GetStatus().String()
}

func toJSON(r *nexus.InferenceResponse, rid string, took time.Duration) gin.H {
	citations := make([]gin.H, 0, len(r.GetCitations()))
	for _, c := range r.GetCitations() {
		citations = append(citations, gin.H{
			"index": c.GetIndex(), "doc_id": c.GetDocId(), "title": c.GetTitle(), "section": c.GetSection(),
			"url": c.GetUrl(), "effective_date": c.GetEffectiveDate(),
		})
	}
	findings := make([]gin.H, 0, len(r.GetCodeFindings()))
	for _, f := range r.GetCodeFindings() {
		findings = append(findings, gin.H{
			"code": f.GetCode(), "program": f.GetProgram(), "role": f.GetRole(), "category": f.GetCategory(),
			"policy_refs": f.GetPolicyRefs(), "requires_prior_auth": f.GetRequiresPriorAuth(),
			"applies_in_state": f.GetAppliesInState(), "in_effect": f.GetInEffect(), "source": f.GetSource(),
		})
	}
	return gin.H{
		"answer":             r.GetAnswer(),
		"status":             r.GetStatus(),
		"route":              r.GetRoute(),
		"citations":          citations,
		"code_findings":      findings,
		"state":              r.GetState(),
		"cached":             r.GetCached(),
		"engine_latency_ms":  r.GetLatencyMs(),
		"gateway_latency_ms": took.Milliseconds(),
		"data_as_of":         r.GetDataAsOf(),
		"request_id":         rid,
	}
}

// requestID reuses a well-formed X-Request-ID from the client or creates one.
func requestID() gin.HandlerFunc {
	return func(c *gin.Context) {
		rid := c.GetHeader(requestIDHeader)
		if !requestIDRe.MatchString(rid) {
			b := make([]byte, 8)
			_, _ = rand.Read(b)
			rid = hex.EncodeToString(b)
		}
		c.Set("request_id", rid)
		c.Header(requestIDHeader, rid)
		c.Next()
	}
}

func rateLimit(l *IPRateLimiter) gin.HandlerFunc {
	return func(c *gin.Context) {
		if !l.Allow(c.ClientIP()) {
			c.Header("Retry-After", "1")
			c.AbortWithStatusJSON(http.StatusTooManyRequests,
				gin.H{"error": "too many requests", "request_id": c.GetString("request_id")})
			return
		}
		c.Next()
	}
}

// accessLog writes one structured line per request. The question text is not logged.
func accessLog() gin.HandlerFunc {
	return func(c *gin.Context) {
		start := time.Now()
		c.Next()
		Logger.Info("request",
			zap.String("request_id", c.GetString("request_id")),
			zap.String("method", c.Request.Method),
			zap.String("path", c.FullPath()),
			zap.Int("status", c.Writer.Status()),
			zap.String("client_ip", c.ClientIP()),
			zap.Duration("latency", time.Since(start)),
		)
	}
}
