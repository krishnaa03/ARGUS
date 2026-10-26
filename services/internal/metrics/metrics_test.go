package metrics

import (
	"net/http"
	"net/http/httptest"
	"runtime"
	"strings"
	"testing"
	"time"
)

func TestMetricsExposeExpectedNames(t *testing.T) {
	m := New()
	m.ObserveHTTP("/orders", http.MethodPost, 201, 20*time.Millisecond)
	m.ObserveDownstream("inventory", true, 5*time.Millisecond)
	m.ObserveDownstream("payments", false, 5*time.Millisecond)
	m.SetFault("cpu_spike", true)
	rec := httptest.NewRecorder()
	m.Handler().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/metrics", nil))
	body := rec.Body.String()
	for _, want := range []string{
		`http_requests_total{method="POST",route="/orders",status="201"} 1`,
		`http_request_duration_seconds_bucket{route="/orders",le="0.025"} 1`,
		`downstream_requests_total{dependency="inventory",outcome="ok"} 1`,
		`downstream_requests_total{dependency="payments",outcome="error"} 1`,
		`downstream_request_duration_seconds_count{dependency="inventory"} 1`,
		`fault_active{kind="cpu_spike"} 1`,
		"go_goroutines",
		"go_memstats_alloc_bytes",
	} {
		if !strings.Contains(body, want) {
			t.Fatalf("metrics output missing %q", want)
		}
	}
	if runtime.GOOS == "linux" {
		for _, want := range []string{"process_resident_memory_bytes", "process_cpu_seconds_total"} {
			if !strings.Contains(body, want) {
				t.Fatalf("metrics output missing %q", want)
			}
		}
	}
	m.SetFault("cpu_spike", false)
	rec = httptest.NewRecorder()
	m.Handler().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/metrics", nil))
	if !strings.Contains(rec.Body.String(), `fault_active{kind="cpu_spike"} 0`) {
		t.Fatal("fault gauge not cleared")
	}
}
