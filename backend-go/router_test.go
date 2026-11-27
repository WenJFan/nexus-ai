package main

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"go.uber.org/zap"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	healthpb "google.golang.org/grpc/health/grpc_health_v1"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"

	"nexus-backend/nexus"
)

// fakeEngine implements nexus.InferenceServiceClient.
type fakeEngine struct {
	nexus.InferenceServiceClient
	resp    *nexus.InferenceResponse
	err     error
	lastReq *nexus.InferenceRequest
	lastMD  metadata.MD
}

func (f *fakeEngine) Predict(ctx context.Context, in *nexus.InferenceRequest, _ ...grpc.CallOption) (*nexus.InferenceResponse, error) {
	f.lastReq = in
	f.lastMD, _ = metadata.FromOutgoingContext(ctx)
	return f.resp, f.err
}

// fakeHealth implements healthpb.HealthClient (only Check is used).
type fakeHealth struct {
	healthpb.HealthClient
	status healthpb.HealthCheckResponse_ServingStatus
	err    error
}

func (f *fakeHealth) Check(context.Context, *healthpb.HealthCheckRequest, ...grpc.CallOption) (*healthpb.HealthCheckResponse, error) {
	if f.err != nil {
		return nil, f.err
	}
	return &healthpb.HealthCheckResponse{Status: f.status}, nil
}

func init() { Logger = zap.NewNop() }

func newTestRouter(engine *fakeEngine, burst int) http.Handler {
	cfg := Config{Timeout: 2 * time.Second, RatePerSecond: 0.001, RateBurst: burst}
	return NewRouter(engine, &fakeHealth{status: healthpb.HealthCheckResponse_SERVING},
		NewIPRateLimiter(cfg.RatePerSecond, cfg.RateBurst, time.Minute), cfg)
}

func post(h http.Handler, body string, ip string, headers map[string]string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, "/ask", strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	req.RemoteAddr = ip + ":12345"
	w := httptest.NewRecorder()
	h.ServeHTTP(w, req)
	return w
}

func okEngine() *fakeEngine {
	return &fakeEngine{resp: &nexus.InferenceResponse{
		Answer: "64493: YES [1]", Status: "success", Route: "code_lookup", State: "OH", LatencyMs: 12,
		Citations:    []*nexus.Citation{{Index: 1, DocId: "LCD L38773", Url: "https://www.cms.gov/x"}},
		CodeFindings: []*nexus.CodeFinding{{Code: "64493", Program: "OPD", RequiresPriorAuth: true, AppliesInState: "yes"}},
	}}
}

func TestAskSuccess(t *testing.T) {
	eng := okEngine()
	w := post(newTestRouter(eng, 5), `{"question":" Does 64493 need PA? ","session_id":"s-1","state":"oh"}`,
		"10.0.0.1", map[string]string{"X-Request-ID": "abc-123"})
	if w.Code != http.StatusOK {
		t.Fatalf("status %d: %s", w.Code, w.Body.String())
	}
	var got map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
		t.Fatal(err)
	}
	if got["request_id"] != "abc-123" || w.Header().Get("X-Request-ID") != "abc-123" {
		t.Errorf("request id not propagated: %v", got["request_id"])
	}
	if got["route"] != "code_lookup" || len(got["citations"].([]any)) != 1 || len(got["code_findings"].([]any)) != 1 {
		t.Errorf("unexpected body: %v", got)
	}
	if eng.lastReq.Question != "Does 64493 need PA?" || eng.lastReq.State != "OH" || eng.lastReq.SessionId != "s-1" {
		t.Errorf("request not normalized: %+v", eng.lastReq)
	}
	if v := eng.lastMD.Get("x-request-id"); len(v) != 1 || v[0] != "abc-123" {
		t.Errorf("metadata missing request id: %v", eng.lastMD)
	}
}

func TestGeneratedRequestIDAndDefaultSession(t *testing.T) {
	eng := okEngine()
	w := post(newTestRouter(eng, 5), `{"question":"hi"}`, "10.0.0.1", map[string]string{"X-Request-ID": "bad id!"})
	if w.Code != http.StatusOK || len(w.Header().Get("X-Request-ID")) != 16 {
		t.Fatalf("want generated 16-char id, got %q (status %d)", w.Header().Get("X-Request-ID"), w.Code)
	}
	if eng.lastReq.SessionId != "default" {
		t.Errorf("session = %q", eng.lastReq.SessionId)
	}
}

func TestValidation(t *testing.T) {
	cases := map[string]string{
		"not json":     `{"question":`,
		"empty":        `{"question":"   "}`,
		"too long":     `{"question":"` + strings.Repeat("x", 2001) + `"}`,
		"bad state":    `{"question":"q","state":"Ohio"}`,
		"bad date":     `{"question":"q","date_of_service":"03/15/2025"}`,
		"bad session":  `{"question":"q","session_id":"a b"}`,
		"huge payload": `{"question":"q","pad":"` + strings.Repeat("x", 20000) + `"}`,
	}
	for name, body := range cases {
		eng := okEngine()
		w := post(newTestRouter(eng, 100), body, "10.0.0.2", nil)
		if w.Code != http.StatusBadRequest {
			t.Errorf("%s: status %d, want 400", name, w.Code)
		}
		if eng.lastReq != nil {
			t.Errorf("%s: engine should not be called", name)
		}
	}
}

func TestForwardedForIsIgnoredWithoutTrustedProxies(t *testing.T) {
	h := newTestRouter(okEngine(), 1)
	post(h, `{"question":"q"}`, "10.0.0.9", map[string]string{"X-Forwarded-For": "1.1.1.1"})
	if w := post(h, `{"question":"q"}`, "10.0.0.9", map[string]string{"X-Forwarded-For": "2.2.2.2"}); w.Code != http.StatusTooManyRequests {
		t.Fatalf("spoofed X-Forwarded-For bypassed the limiter: %d", w.Code)
	}
}

func TestRateLimitIsPerClient(t *testing.T) {
	h := newTestRouter(okEngine(), 2)
	for i := 0; i < 2; i++ {
		if w := post(h, `{"question":"q"}`, "10.0.0.3", nil); w.Code != http.StatusOK {
			t.Fatalf("request %d: %d", i, w.Code)
		}
	}
	if w := post(h, `{"question":"q"}`, "10.0.0.3", nil); w.Code != http.StatusTooManyRequests || w.Header().Get("Retry-After") == "" {
		t.Fatalf("third request: %d, want 429 with Retry-After", w.Code)
	}
	if w := post(h, `{"question":"q"}`, "10.0.0.4", nil); w.Code != http.StatusOK {
		t.Fatalf("other client should not be limited: %d", w.Code)
	}
}

func TestGRPCErrorMapping(t *testing.T) {
	cases := []struct {
		code codes.Code
		want int
	}{
		{codes.InvalidArgument, 400}, {codes.ResourceExhausted, 429}, {codes.DeadlineExceeded, 504},
		{codes.Unavailable, 503}, {codes.Internal, 502}, {codes.Unknown, 502},
	}
	for _, tc := range cases {
		eng := &fakeEngine{err: status.Error(tc.code, "boom")}
		w := post(newTestRouter(eng, 100), `{"question":"q"}`, "10.0.0.5", nil)
		if w.Code != tc.want {
			t.Errorf("%s: got %d want %d", tc.code, w.Code, tc.want)
		}
		if tc.code == codes.Internal && strings.Contains(w.Body.String(), "boom") {
			t.Errorf("internal error text leaked: %s", w.Body.String())
		}
	}
}

func TestHealthz(t *testing.T) {
	cfg := Config{Timeout: time.Second, RatePerSecond: 1, RateBurst: 1}
	for _, tc := range []struct {
		h    *fakeHealth
		want int
	}{
		{&fakeHealth{status: healthpb.HealthCheckResponse_SERVING}, 200},
		{&fakeHealth{status: healthpb.HealthCheckResponse_NOT_SERVING}, 503},
		{&fakeHealth{err: status.Error(codes.Unavailable, "down")}, 503},
	} {
		h := NewRouter(okEngine(), tc.h, NewIPRateLimiter(1, 1, time.Minute), cfg)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/healthz", nil))
		if w.Code != tc.want {
			t.Errorf("health %+v: got %d want %d", tc.h, w.Code, tc.want)
		}
	}
}

func TestLimiterCleanup(t *testing.T) {
	l := NewIPRateLimiter(1, 1, time.Minute)
	now := time.Now()
	l.now = func() time.Time { return now }
	l.Allow("a")
	l.Allow("b")
	now = now.Add(2 * time.Minute)
	l.Allow("b")
	if removed := l.Cleanup(); removed != 1 || l.Size() != 1 {
		t.Fatalf("removed %d, size %d", removed, l.Size())
	}
}

func TestUIIsServed(t *testing.T) {
	h := newTestRouter(&fakeEngine{}, 5)
	for path, want := range map[string]string{
		"/":               "text/html",
		"/static/app.js":  "javascript",
		"/static/app.css": "text/css",
	} {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, httptest.NewRequest(http.MethodGet, path, nil))
		if w.Code != http.StatusOK {
			t.Fatalf("GET %s: status %d", path, w.Code)
		}
		if ct := w.Header().Get("Content-Type"); !strings.Contains(ct, want) {
			t.Errorf("GET %s: content type %q, want %q", path, ct, want)
		}
		if csp := w.Header().Get("Content-Security-Policy"); !strings.Contains(csp, "default-src 'self'") {
			t.Errorf("GET %s: missing CSP, got %q", path, csp)
		}
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/static/missing.js", nil))
	if w.Code != http.StatusNotFound {
		t.Errorf("missing asset: status %d, want 404", w.Code)
	}
}
