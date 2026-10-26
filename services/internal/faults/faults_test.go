package faults

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"
)

func okHandler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
}

func TestInjectRejectsSecondFaultAndUnknownKind(t *testing.T) {
	e := New(nil)
	if _, err := e.Inject("bogus", nil); !errors.Is(err, ErrUnknownKind) {
		t.Fatalf("expected unknown kind, got %v", err)
	}
	if _, err := e.Inject(KindSlowHandler, map[string]any{"ms": 1}); err != nil {
		t.Fatal(err)
	}
	if _, err := e.Inject(KindSlowHandler, nil); !errors.Is(err, ErrAlreadyActive) {
		t.Fatalf("expected already active, got %v", err)
	}
	if !e.Clear() {
		t.Fatal("expected clear to report true")
	}
	if e.Clear() {
		t.Fatal("expected second clear to report false")
	}
	if e.Active() != nil {
		t.Fatal("expected no active fault")
	}
}

func TestErrorBurstFractionIsExact(t *testing.T) {
	e := New(nil)
	if _, err := e.Inject(KindErrorBurst, map[string]any{"fraction": 0.3}); err != nil {
		t.Fatal(err)
	}
	h := e.Middleware()(okHandler())
	failures := 0
	for i := 0; i < 100; i++ {
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/", nil))
		if rec.Code == http.StatusInternalServerError {
			failures++
		}
	}
	if failures != 30 {
		t.Fatalf("failures = %d, want 30", failures)
	}
	e.Clear()
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("after clear status = %d", rec.Code)
	}
}

func TestErrorBurstRejectsBadFraction(t *testing.T) {
	e := New(nil)
	if _, err := e.Inject(KindErrorBurst, map[string]any{"fraction": 1.5}); !errors.Is(err, ErrBadParams) {
		t.Fatalf("expected bad params, got %v", err)
	}
	if _, err := e.Inject(KindErrorBurst, map[string]any{"fraction": "x"}); !errors.Is(err, ErrBadParams) {
		t.Fatalf("expected bad params, got %v", err)
	}
	if e.Active() != nil {
		t.Fatal("failed inject must not leave a fault active")
	}
}

func TestSlowHandlerAddsLatency(t *testing.T) {
	e := New(nil)
	var slept time.Duration
	e.sleep = func(_ context.Context, d time.Duration) { slept += d }
	if _, err := e.Inject(KindSlowHandler, map[string]any{"ms": float64(250)}); err != nil {
		t.Fatal(err)
	}
	h := e.Middleware()(okHandler())
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/", nil))
	if slept != 250*time.Millisecond || rec.Code != http.StatusOK {
		t.Fatalf("slept %v status %d", slept, rec.Code)
	}
	e.Clear()
	h.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "/", nil))
	if slept != 250*time.Millisecond {
		t.Fatal("slow handler still active after clear")
	}
}

func TestCPUSpikeStartsAndStops(t *testing.T) {
	var mu sync.Mutex
	events := []string{}
	e := New(func(kind string, active bool) {
		mu.Lock()
		defer mu.Unlock()
		events = append(events, kind+":"+map[bool]string{true: "on", false: "off"}[active])
	})
	st, err := e.Inject(KindCPUSpike, map[string]any{"workers": 2})
	if err != nil {
		t.Fatal(err)
	}
	if st.Params["workers"] != 2 || st.Kind != KindCPUSpike {
		t.Fatalf("unexpected status %+v", st)
	}
	time.Sleep(20 * time.Millisecond)
	done := make(chan struct{})
	go func() {
		e.Clear()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("clear did not stop cpu workers")
	}
	mu.Lock()
	defer mu.Unlock()
	if len(events) != 2 || events[0] != "cpu_spike:on" || events[1] != "cpu_spike:off" {
		t.Fatalf("events = %v", events)
	}
	if _, err := e.Inject(KindCPUSpike, map[string]any{"workers": 0}); !errors.Is(err, ErrBadParams) {
		t.Fatalf("expected bad params, got %v", err)
	}
}

func TestMemoryLeakRetainsAndReleases(t *testing.T) {
	e := New(nil)
	e.sleep = func(ctx context.Context, _ time.Duration) { <-ctx.Done() }
	if _, err := e.Inject(KindMemoryLeak, map[string]any{"mb_per_sec": 1, "max_mb": 4}); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(2 * time.Second)
	for {
		e.retainedMu.Lock()
		n := len(e.retained)
		e.retainedMu.Unlock()
		if n >= 1 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("memory leak never allocated")
		}
		time.Sleep(5 * time.Millisecond)
	}
	e.Clear()
	e.retainedMu.Lock()
	defer e.retainedMu.Unlock()
	if e.retained != nil {
		t.Fatal("retained memory not released")
	}
	if _, err := e.Inject(KindMemoryLeak, map[string]any{"mb_per_sec": 0}); !errors.Is(err, ErrBadParams) {
		t.Fatalf("expected bad params, got %v", err)
	}
}

func TestParamParsing(t *testing.T) {
	if v, err := intParam(map[string]any{"x": 2.5}, "x", 1); err == nil {
		t.Fatalf("expected error for fractional int, got %d", v)
	}
	if v, err := intParam(map[string]any{"x": int64(9)}, "x", 1); err != nil || v != 9 {
		t.Fatalf("int64 parse: %v %d", err, v)
	}
	if v, err := floatParam(map[string]any{"x": 3}, "x", 1); err != nil || v != 3 {
		t.Fatalf("float from int: %v %v", err, v)
	}
	if v, err := floatParam(nil, "x", 0.7); err != nil || v != 0.7 {
		t.Fatalf("float default: %v %v", err, v)
	}
}
