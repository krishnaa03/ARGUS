package gateway

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/go-chi/chi/v5"

	"github.com/KrishnaSaraf03/ARGUS/services/internal/clients"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/metrics"
)

func upstream(t *testing.T, handler http.HandlerFunc) *Gateway {
	t.Helper()
	srv := httptest.NewServer(handler)
	t.Cleanup(srv.Close)
	return &Gateway{Orders: clients.New("orders", srv.URL, 300*time.Millisecond, metrics.New())}
}

func router(g *Gateway) chi.Router {
	r := chi.NewRouter()
	g.Register(r)
	return r
}

func TestForwardsCreateAndGet(t *testing.T) {
	var seenBody, seenPath string
	g := upstream(t, func(w http.ResponseWriter, r *http.Request) {
		raw, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
		}
		seenBody, seenPath = string(raw), r.URL.Path
		if r.Method == http.MethodPost {
			w.WriteHeader(http.StatusCreated)
		}
		if _, err := w.Write([]byte(`{"id":"o1"}`)); err != nil {
			return
		}
	})
	r := router(g)
	rec := httptest.NewRecorder()
	r.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/orders", strings.NewReader(`{"sku":"a","qty":1}`)))
	if rec.Code != http.StatusCreated || !strings.Contains(seenBody, `"sku":"a"`) || seenPath != "/orders" {
		t.Fatalf("create: %d body %q path %q", rec.Code, seenBody, seenPath)
	}
	if rec.Header().Get("Content-Type") != "application/json" {
		t.Fatalf("content type %q", rec.Header().Get("Content-Type"))
	}
	rec = httptest.NewRecorder()
	r.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/orders/o1", nil))
	if rec.Code != http.StatusOK || seenPath != "/orders/o1" {
		t.Fatalf("get: %d path %q", rec.Code, seenPath)
	}
}

func TestPassesThroughClientErrorsAsProblem(t *testing.T) {
	g := upstream(t, func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/problem+json")
		w.WriteHeader(http.StatusConflict)
		if _, err := w.Write([]byte(`{"title":"insufficient stock","status":409}`)); err != nil {
			return
		}
	})
	rec := httptest.NewRecorder()
	router(g).ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/orders", strings.NewReader(`{"sku":"a","qty":1}`)))
	if rec.Code != http.StatusConflict || rec.Header().Get("Content-Type") != "application/problem+json" {
		t.Fatalf("passthrough: %d %q", rec.Code, rec.Header().Get("Content-Type"))
	}
}

func TestMaps5xxAndUnreachableTo502(t *testing.T) {
	g := upstream(t, func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
	})
	rec := httptest.NewRecorder()
	router(g).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/orders/o1", nil))
	if rec.Code != http.StatusBadGateway || !strings.Contains(rec.Body.String(), "orders responded 500") {
		t.Fatalf("5xx: %d %s", rec.Code, rec.Body.String())
	}
	dead := &Gateway{Orders: clients.New("orders", "http://127.0.0.1:1", 100*time.Millisecond, nil)}
	rec = httptest.NewRecorder()
	router(dead).ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/orders/o1", nil))
	if rec.Code != http.StatusBadGateway {
		t.Fatalf("unreachable: %d", rec.Code)
	}
	if err := dead.Ready(context.Background()); err == nil {
		t.Fatal("expected not ready")
	}
}

func TestReadyAndBadJSON(t *testing.T) {
	g := upstream(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/healthz" {
			w.WriteHeader(http.StatusOK)
			return
		}
		w.WriteHeader(http.StatusTeapot)
	})
	if err := g.Ready(context.Background()); err != nil {
		t.Fatal(err)
	}
	rec := httptest.NewRecorder()
	router(g).ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/orders", strings.NewReader(`{bad`)))
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("bad json: %d", rec.Code)
	}
	unhealthy := upstream(t, func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusServiceUnavailable) })
	if err := unhealthy.Ready(context.Background()); err == nil {
		t.Fatal("expected unhealthy")
	}
}
