package faults

import (
	"context"
	"errors"
	"fmt"
	"math"
	"net/http"
	"runtime"
	"runtime/debug"
	"sync"
	"sync/atomic"
	"time"
)

const (
	KindCPUSpike    = "cpu_spike"
	KindMemoryLeak  = "memory_leak"
	KindErrorBurst  = "error_burst"
	KindSlowHandler = "slow_handler"
)

var Kinds = []string{KindCPUSpike, KindMemoryLeak, KindErrorBurst, KindSlowHandler}

var (
	ErrAlreadyActive = errors.New("a fault is already active")
	ErrUnknownKind   = errors.New("unknown fault kind")
	ErrBadParams     = errors.New("invalid fault params")
)

type Status struct {
	Kind      string         `json:"kind"`
	Params    map[string]any `json:"params"`
	StartedAt time.Time      `json:"started_at"`
}

type Observer func(kind string, active bool)

type Engine struct {
	mu         sync.Mutex
	active     *Status
	cancel     context.CancelFunc
	done       chan struct{}
	retained   [][]byte
	retainedMu sync.Mutex
	counter    atomic.Uint64
	errorFrac  atomic.Uint64
	slowMillis atomic.Int64
	observer   Observer
	now        func() time.Time
	sleep      func(context.Context, time.Duration)
}

func New(observer Observer) *Engine {
	if observer == nil {
		observer = func(string, bool) {}
	}
	return &Engine{
		observer: observer,
		now:      time.Now,
		sleep: func(ctx context.Context, d time.Duration) {
			t := time.NewTimer(d)
			defer t.Stop()
			select {
			case <-ctx.Done():
			case <-t.C:
			}
		},
	}
}

func (e *Engine) Active() *Status {
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.active == nil {
		return nil
	}
	copied := *e.active
	return &copied
}

func (e *Engine) Inject(kind string, params map[string]any) (Status, error) {
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.active != nil {
		return Status{}, ErrAlreadyActive
	}
	if params == nil {
		params = map[string]any{}
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	var normalized map[string]any
	var err error
	switch kind {
	case KindCPUSpike:
		normalized, err = e.startCPU(ctx, done, params)
	case KindMemoryLeak:
		normalized, err = e.startMemory(ctx, done, params)
	case KindErrorBurst:
		normalized, err = e.startErrors(params)
		close(done)
	case KindSlowHandler:
		normalized, err = e.startSlow(params)
		close(done)
	default:
		err = fmt.Errorf("%w: %q", ErrUnknownKind, kind)
	}
	if err != nil {
		cancel()
		return Status{}, err
	}
	e.active = &Status{Kind: kind, Params: normalized, StartedAt: e.now().UTC()}
	e.cancel = cancel
	e.done = done
	e.observer(kind, true)
	return *e.active, nil
}

func (e *Engine) Clear() bool {
	e.mu.Lock()
	if e.active == nil {
		e.mu.Unlock()
		return false
	}
	kind := e.active.Kind
	cancel, done := e.cancel, e.done
	e.active, e.cancel, e.done = nil, nil, nil
	e.errorFrac.Store(0)
	e.slowMillis.Store(0)
	e.mu.Unlock()
	cancel()
	<-done
	e.retainedMu.Lock()
	e.retained = nil
	e.retainedMu.Unlock()
	if kind == KindMemoryLeak {
		debug.FreeOSMemory()
	}
	e.observer(kind, false)
	return true
}

func (e *Engine) startCPU(ctx context.Context, done chan struct{}, params map[string]any) (map[string]any, error) {
	workers, err := intParam(params, "workers", runtime.NumCPU())
	if err != nil {
		return nil, err
	}
	if workers < 1 || workers > 64 {
		return nil, fmt.Errorf("%w: workers must be in 1..64", ErrBadParams)
	}
	var wg sync.WaitGroup
	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			x := 1.0001
			for ctx.Err() == nil {
				for j := 0; j < 1_000_000; j++ {
					x = math.Sqrt(x*x + 1)
				}
				runtime.Gosched()
			}
			_ = x
		}()
	}
	go func() {
		wg.Wait()
		close(done)
	}()
	return map[string]any{"workers": workers}, nil
}

func (e *Engine) startMemory(ctx context.Context, done chan struct{}, params map[string]any) (map[string]any, error) {
	rate, err := intParam(params, "mb_per_sec", 5)
	if err != nil {
		return nil, err
	}
	maxMB, err := intParam(params, "max_mb", 512)
	if err != nil {
		return nil, err
	}
	if rate < 1 || rate > 256 || maxMB < 1 || maxMB > 4096 {
		return nil, fmt.Errorf("%w: mb_per_sec in 1..256 and max_mb in 1..4096", ErrBadParams)
	}
	go func() {
		defer close(done)
		total := 0
		for ctx.Err() == nil && total < maxMB {
			chunk := make([]byte, rate<<20)
			for i := 0; i < len(chunk); i += 4096 {
				chunk[i] = 1
			}
			e.retainedMu.Lock()
			e.retained = append(e.retained, chunk)
			e.retainedMu.Unlock()
			total += rate
			e.sleep(ctx, time.Second)
		}
		<-ctx.Done()
	}()
	return map[string]any{"mb_per_sec": rate, "max_mb": maxMB}, nil
}

func (e *Engine) startErrors(params map[string]any) (map[string]any, error) {
	fraction, err := floatParam(params, "fraction", 0.5)
	if err != nil {
		return nil, err
	}
	if fraction <= 0 || fraction > 1 {
		return nil, fmt.Errorf("%w: fraction must be in (0, 1]", ErrBadParams)
	}
	e.counter.Store(0)
	e.errorFrac.Store(math.Float64bits(fraction))
	return map[string]any{"fraction": fraction}, nil
}

func (e *Engine) startSlow(params map[string]any) (map[string]any, error) {
	ms, err := intParam(params, "ms", 800)
	if err != nil {
		return nil, err
	}
	if ms < 1 || ms > 60000 {
		return nil, fmt.Errorf("%w: ms must be in 1..60000", ErrBadParams)
	}
	e.slowMillis.Store(int64(ms))
	return map[string]any{"ms": ms}, nil
}

func (e *Engine) shouldFail() bool {
	bits := e.errorFrac.Load()
	if bits == 0 {
		return false
	}
	fraction := math.Float64frombits(bits)
	n := e.counter.Add(1)
	return math.Floor(float64(n)*fraction) > math.Floor(float64(n-1)*fraction)
}

func (e *Engine) Middleware() func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if ms := e.slowMillis.Load(); ms > 0 {
				e.sleep(r.Context(), time.Duration(ms)*time.Millisecond)
			}
			if e.shouldFail() {
				w.Header().Set("Content-Type", "application/problem+json")
				w.WriteHeader(http.StatusInternalServerError)
				if _, err := w.Write([]byte(`{"type":"about:blank","title":"injected error burst","status":500}`)); err != nil {
					return
				}
				return
			}
			next.ServeHTTP(w, r)
		})
	}
}

func intParam(params map[string]any, key string, def int) (int, error) {
	raw, ok := params[key]
	if !ok || raw == nil {
		return def, nil
	}
	switch v := raw.(type) {
	case int:
		return v, nil
	case int64:
		return int(v), nil
	case float64:
		if v != math.Trunc(v) {
			return 0, fmt.Errorf("%w: %s must be an integer", ErrBadParams, key)
		}
		return int(v), nil
	default:
		return 0, fmt.Errorf("%w: %s must be an integer", ErrBadParams, key)
	}
}

func floatParam(params map[string]any, key string, def float64) (float64, error) {
	raw, ok := params[key]
	if !ok || raw == nil {
		return def, nil
	}
	switch v := raw.(type) {
	case float64:
		return v, nil
	case int:
		return float64(v), nil
	case int64:
		return float64(v), nil
	default:
		return 0, fmt.Errorf("%w: %s must be a number", ErrBadParams, key)
	}
}
