package clients

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/KrishnaSaraf03/ARGUS/services/internal/metrics"
)

func TestClientPropagatesRequestIDAndDecodes(t *testing.T) {
	var gotID, gotCT string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotID = r.Header.Get("X-Request-Id")
		gotCT = r.Header.Get("Content-Type")
		w.WriteHeader(http.StatusCreated)
		if _, err := w.Write([]byte(`{"id":"o1"}`)); err != nil {
			return
		}
	}))
	defer srv.Close()
	m := metrics.New()
	c := New("orders", srv.URL, time.Second, m)
	req := httptest.NewRequest(http.MethodGet, "/", nil)
	req.Header.Set("X-Request-Id", "rid-1")
	ctx := requestContext(req)
	var out struct {
		ID string `json:"id"`
	}
	status, err := c.DoJSON(ctx, http.MethodPost, "/orders", map[string]any{"sku": "x"}, &out)
	if err != nil || status != http.StatusCreated || out.ID != "o1" {
		t.Fatalf("unexpected: %v %d %+v", err, status, out)
	}
	if gotID != "rid-1" || gotCT != "application/json" {
		t.Fatalf("headers: id=%q ct=%q", gotID, gotCT)
	}
	rec := httptest.NewRecorder()
	m.Handler().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/metrics", nil))
	if !strings.Contains(rec.Body.String(), `downstream_requests_total{dependency="orders",outcome="ok"} 1`) {
		t.Fatal("downstream metric not recorded")
	}
}

func TestClientErrors(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/500":
			w.WriteHeader(http.StatusInternalServerError)
		case "/409":
			w.WriteHeader(http.StatusConflict)
		case "/slow":
			time.Sleep(200 * time.Millisecond)
		case "/badjson":
			if _, err := w.Write([]byte("{")); err != nil {
				return
			}
		}
	}))
	defer srv.Close()
	c := New("dep", srv.URL, 50*time.Millisecond, metrics.New())
	_, err := c.Do(context.Background(), http.MethodGet, "/500", nil)
	var se *StatusError
	if !errors.As(err, &se) || se.Status != 500 {
		t.Fatalf("expected status error, got %v", err)
	}
	resp, err := c.Do(context.Background(), http.MethodGet, "/409", nil)
	if err != nil || resp.Status != http.StatusConflict {
		t.Fatalf("4xx must not be an error: %v %d", err, resp.Status)
	}
	if _, err := c.Do(context.Background(), http.MethodGet, "/slow", nil); !errors.Is(err, ErrUnavailable) {
		t.Fatalf("expected unavailable on timeout, got %v", err)
	}
	var out map[string]any
	if _, err := c.DoJSON(context.Background(), http.MethodGet, "/badjson", nil, &out); err == nil {
		t.Fatal("expected decode error")
	}
	unreachable := New("dep", "http://127.0.0.1:1", 50*time.Millisecond, nil)
	if _, err := unreachable.Do(context.Background(), http.MethodGet, "/", nil); !errors.Is(err, ErrUnavailable) {
		t.Fatalf("expected unavailable, got %v", err)
	}
}
