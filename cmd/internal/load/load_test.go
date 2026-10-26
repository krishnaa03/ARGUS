package load

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestIntervalAndPercentile(t *testing.T) {
	if Interval(20) != 50*time.Millisecond || Interval(0) != time.Second {
		t.Fatalf("interval: %v %v", Interval(20), Interval(0))
	}
	if Percentile(nil, 0.5) != 0 {
		t.Fatal("empty percentile")
	}
	s := []float64{5, 1, 4, 2, 3}
	if Percentile(s, 0.5) != 3 || Percentile(s, 0.95) != 4 || Percentile(s, 1) != 5 {
		t.Fatalf("percentiles: %v %v %v", Percentile(s, 0.5), Percentile(s, 0.95), Percentile(s, 1))
	}
	if SKU(7) != "sku-007" {
		t.Fatal(SKU(7))
	}
}

func TestRunAgainstFakeGateway(t *testing.T) {
	var posts, gets atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			posts.Add(1)
			w.WriteHeader(http.StatusCreated)
			if _, err := w.Write([]byte(`{"id":"abc"}`)); err != nil {
				return
			}
			return
		}
		gets.Add(1)
		if strings.HasPrefix(r.URL.Path, "/orders/") {
			if _, err := w.Write([]byte(`{"id":"abc"}`)); err != nil {
				return
			}
			return
		}
		w.WriteHeader(http.StatusInternalServerError)
	}))
	defer srv.Close()
	var out bytes.Buffer
	g := New(Config{Gateway: srv.URL, RPS: 200, Duration: 300 * time.Millisecond, Report: 100 * time.Millisecond}, &out)
	if err := g.Run(context.Background()); err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(out.String()), "\n")
	if len(lines) < 2 {
		t.Fatalf("expected periodic reports, got %q", out.String())
	}
	var last Summary
	if err := json.Unmarshal([]byte(lines[len(lines)-1]), &last); err != nil {
		t.Fatal(err)
	}
	if last.Sent < 20 || last.OK != last.Sent || last.Errors != 0 {
		t.Fatalf("summary: %+v", last)
	}
	if posts.Load() == 0 {
		t.Fatal("no orders posted")
	}
}

func TestRunNeverPanicsOnDeadGateway(t *testing.T) {
	var out bytes.Buffer
	g := New(Config{Gateway: "http://127.0.0.1:1", RPS: 100, Duration: 150 * time.Millisecond, Report: time.Hour}, &out)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	if err := g.Run(ctx); err != nil {
		t.Fatal(err)
	}
	var last Summary
	if err := json.Unmarshal(bytes.TrimSpace(out.Bytes()), &last); err != nil {
		t.Fatal(err)
	}
	if last.Errors == 0 || last.OK != 0 {
		t.Fatalf("expected only errors, got %+v", last)
	}
}

func TestPickMixesReadsOnceOrdersExist(t *testing.T) {
	g := New(Config{Gateway: "http://x", SKUs: 3}, &bytes.Buffer{})
	method, path, body := g.pick()
	if method != http.MethodPost || path != "/orders" || !strings.Contains(string(body), "sku-00") {
		t.Fatalf("first pick: %s %s %s", method, path, body)
	}
	for i := 0; i < 300; i++ {
		g.remember("o1")
	}
	if len(g.recent) != 256 {
		t.Fatalf("recent ring = %d", len(g.recent))
	}
	gets := 0
	for i := 0; i < 500; i++ {
		if m, _, _ := g.pick(); m == http.MethodGet {
			gets++
		}
	}
	if gets < 50 || gets > 160 {
		t.Fatalf("gets = %d, expected roughly 20%%", gets)
	}
}
