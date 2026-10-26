package httpserver

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/KrishnaSaraf03/ARGUS/services/internal/metrics"
)

func newTestServer(ready ReadyFunc, business func(http.Handler) http.Handler) *Server {
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	s := New(log, metrics.New(), ready, business)
	s.Business().Get("/hello", func(w http.ResponseWriter, r *http.Request) {
		if _, err := w.Write([]byte("hi " + RequestID(r.Context()))); err != nil {
			return
		}
	})
	s.Business().Get("/boom", func(http.ResponseWriter, *http.Request) {
		panic("kaboom")
	})
	return s
}

func TestRequestIDPropagation(t *testing.T) {
	s := newTestServer(nil, nil)
	req := httptest.NewRequest(http.MethodGet, "/hello", nil)
	req.Header.Set(HeaderRequestID, "abc-123")
	rec := httptest.NewRecorder()
	s.Router.ServeHTTP(rec, req)
	if rec.Header().Get(HeaderRequestID) != "abc-123" || !strings.Contains(rec.Body.String(), "hi abc-123") {
		t.Fatalf("request id not propagated: %q %q", rec.Header().Get(HeaderRequestID), rec.Body.String())
	}
	rec = httptest.NewRecorder()
	s.Router.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/hello", nil))
	if rec.Header().Get(HeaderRequestID) == "" {
		t.Fatal("request id not generated")
	}
}

func TestHealthReadyAndMetrics(t *testing.T) {
	readyErr := errors.New("db down")
	s := newTestServer(func(context.Context) error { return readyErr }, nil)
	rec := httptest.NewRecorder()
	s.Router.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("healthz = %d", rec.Code)
	}
	rec = httptest.NewRecorder()
	s.Router.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if rec.Code != http.StatusServiceUnavailable || !strings.Contains(rec.Body.String(), "db down") {
		t.Fatalf("readyz = %d %s", rec.Code, rec.Body.String())
	}
	readyErr = nil
	s = newTestServer(func(context.Context) error { return nil }, nil)
	rec = httptest.NewRecorder()
	s.Router.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("readyz = %d", rec.Code)
	}
	s.Router.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "/hello", nil))
	rec = httptest.NewRecorder()
	s.Router.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/metrics", nil))
	if !strings.Contains(rec.Body.String(), `http_requests_total{method="GET",route="/hello",status="200"} 1`) {
		t.Fatalf("metrics missing route counter: %s", rec.Body.String())
	}
	if strings.Contains(rec.Body.String(), `route="/metrics"`) {
		t.Fatal("metrics endpoint must not be instrumented")
	}
}

func TestBusinessMiddlewareSkipsHealth(t *testing.T) {
	block := func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusTeapot)
		})
	}
	s := newTestServer(nil, block)
	rec := httptest.NewRecorder()
	s.Router.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/hello", nil))
	if rec.Code != http.StatusTeapot {
		t.Fatalf("business route not wrapped: %d", rec.Code)
	}
	rec = httptest.NewRecorder()
	s.Router.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("healthz wrapped by business middleware: %d", rec.Code)
	}
}

func TestRecovererAndNotFound(t *testing.T) {
	s := newTestServer(nil, nil)
	rec := httptest.NewRecorder()
	s.Router.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/boom", nil))
	if rec.Code != http.StatusInternalServerError || rec.Header().Get("Content-Type") != "application/problem+json" {
		t.Fatalf("panic not recovered: %d %s", rec.Code, rec.Header().Get("Content-Type"))
	}
	rec = httptest.NewRecorder()
	s.Router.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/nowhere", nil))
	if rec.Code != http.StatusNotFound || rec.Header().Get("Content-Type") != "application/problem+json" {
		t.Fatalf("not found: %d", rec.Code)
	}
	rec = httptest.NewRecorder()
	s.Router.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/hello", nil))
	if rec.Code != http.StatusMethodNotAllowed {
		t.Fatalf("method not allowed: %d", rec.Code)
	}
}

func freePort(t *testing.T) int {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := l.Addr().(*net.TCPAddr).Port
	closeOrFail(t, l)
	return port
}

func closeOrFail(t *testing.T, c io.Closer) {
	t.Helper()
	if err := c.Close(); err != nil {
		t.Errorf("close: %v", err)
	}
}

func TestRunGracefulShutdown(t *testing.T) {
	s := newTestServer(nil, nil)
	port, admin := freePort(t), freePort(t)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() {
		done <- s.Run(ctx, RunConfig{Port: port, AdminPort: admin, Admin: http.NotFoundHandler(), Drain: time.Second})
	}()
	var resp *http.Response
	var err error
	for i := 0; i < 50; i++ {
		resp, err = http.Get("http://127.0.0.1:" + itoa(port) + "/healthz")
		if err == nil {
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	if err != nil {
		t.Fatalf("server never came up: %v", err)
	}
	closeOrFail(t, resp.Body)
	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("run returned error: %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("server did not shut down")
	}
}

func TestRunListenFailure(t *testing.T) {
	s := newTestServer(nil, nil)
	l, err := net.Listen("tcp", ":0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { closeOrFail(t, l) })
	port := l.Addr().(*net.TCPAddr).Port
	err = s.Run(context.Background(), RunConfig{Port: port, AdminPort: freePort(t), Drain: time.Second})
	if err == nil {
		t.Fatal("expected listen error")
	}
}

func itoa(n int) string {
	return strconv.Itoa(n)
}
