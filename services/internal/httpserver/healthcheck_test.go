package httpserver

import (
	"net"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestHealthcheckRequested(t *testing.T) {
	if !HealthcheckRequested([]string{"-healthcheck"}) {
		t.Fatal("expected flag to be recognised")
	}
	if HealthcheckRequested(nil) || HealthcheckRequested([]string{"serve"}) {
		t.Fatal("unexpected flag match")
	}
}

func TestHealthcheckAgainstListener(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
	srv := httptest.NewServer(mux)
	defer srv.Close()
	_, port, err := net.SplitHostPort(srv.Listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	if code := Healthcheck(port); code != 0 {
		t.Fatalf("expected exit 0, got %d", code)
	}
	srv.Close()
	if code := Healthcheck(port); code != 1 {
		t.Fatalf("expected exit 1 after close, got %d", code)
	}
}

func TestHealthcheckNon200(t *testing.T) {
	mux := http.NewServeMux()
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusServiceUnavailable) })
	srv := httptest.NewServer(mux)
	defer srv.Close()
	_, port, _ := net.SplitHostPort(srv.Listener.Addr().String())
	if code := Healthcheck(port); code != 1 {
		t.Fatalf("expected exit 1, got %d", code)
	}
}
