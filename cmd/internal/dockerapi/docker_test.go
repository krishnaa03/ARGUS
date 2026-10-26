package dockerapi

import (
	"context"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestFakeLifecycle(t *testing.T) {
	f := NewFake("a")
	ctx := context.Background()
	if ok, err := f.Running(ctx, "a"); err != nil || !ok {
		t.Fatalf("running: %v %v", ok, err)
	}
	if err := f.Kill(ctx, "a"); err != nil {
		t.Fatal(err)
	}
	if ok, _ := f.Running(ctx, "a"); ok {
		t.Fatal("expected stopped")
	}
	if err := f.Start(ctx, "a"); err != nil {
		t.Fatal(err)
	}
	if err := f.Restart(ctx, "a"); err != nil {
		t.Fatal(err)
	}
	if err := f.Kill(ctx, "missing"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("expected not found, got %v", err)
	}
	f.Fail = errors.New("daemon down")
	if _, err := f.Running(ctx, "a"); err == nil {
		t.Fatal("expected failure")
	}
	if err := f.Close(); err != nil {
		t.Fatal(err)
	}
	if len(f.Calls) != 7 {
		t.Fatalf("calls = %v", f.Calls)
	}
}

type fakeDaemon struct {
	mu      sync.Mutex
	running map[string]bool
	calls   []string
}

func (d *fakeDaemon) handler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		d.mu.Lock()
		defer d.mu.Unlock()
		d.calls = append(d.calls, r.Method+" "+r.URL.RequestURI())
		parts := strings.Split(strings.TrimPrefix(r.URL.Path, "/v1.43/containers/"), "/")
		name := parts[0]
		state, ok := d.running[name]
		if !ok {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		switch parts[1] {
		case "json":
			if _, err := w.Write([]byte(`{"State":{"Running":` + map[bool]string{true: "true", false: "false"}[state] + `}}`)); err != nil {
				return
			}
		case "kill":
			if !state {
				w.WriteHeader(http.StatusConflict)
				if _, err := w.Write([]byte(`{"message":"not running"}`)); err != nil {
					return
				}
				return
			}
			d.running[name] = false
			w.WriteHeader(http.StatusNoContent)
		case "start":
			if state {
				w.WriteHeader(http.StatusNotModified)
				return
			}
			d.running[name] = true
			w.WriteHeader(http.StatusNoContent)
		case "restart":
			d.running[name] = true
			w.WriteHeader(http.StatusNoContent)
		default:
			w.WriteHeader(http.StatusBadRequest)
		}
	})
}

func TestEngineOverTCP(t *testing.T) {
	d := &fakeDaemon{running: map[string]bool{"argus-orders": true}}
	srv := httptest.NewServer(d.handler())
	defer srv.Close()
	e, err := NewWithHost("tcp://" + strings.TrimPrefix(srv.URL, "http://"))
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	if ok, err := e.Running(ctx, "argus-orders"); err != nil || !ok {
		t.Fatalf("running: %v %v", ok, err)
	}
	if err := e.Kill(ctx, "argus-orders"); err != nil {
		t.Fatal(err)
	}
	if ok, _ := e.Running(ctx, "argus-orders"); ok {
		t.Fatal("expected stopped after kill")
	}
	if err := e.Kill(ctx, "argus-orders"); err == nil {
		t.Fatal("expected conflict error when killing a stopped container")
	}
	if err := e.Start(ctx, "argus-orders"); err != nil {
		t.Fatal(err)
	}
	if err := e.Start(ctx, "argus-orders"); err != nil {
		t.Fatalf("starting a running container must be a no-op: %v", err)
	}
	if err := e.Restart(ctx, "argus-orders"); err != nil {
		t.Fatal(err)
	}
	if _, err := e.Running(ctx, "nope"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("expected not found, got %v", err)
	}
	if err := e.Close(); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(strings.Join(d.calls, "\n"), "POST /v1.43/containers/argus-orders/kill?signal=SIGKILL") {
		t.Fatalf("calls: %v", d.calls)
	}
}

func TestEngineOverUnixSocket(t *testing.T) {
	sock := filepath.Join(t.TempDir(), "d.sock")
	l, err := net.Listen("unix", sock)
	if err != nil {
		t.Fatal(err)
	}
	d := &fakeDaemon{running: map[string]bool{"c": false}}
	srv := &http.Server{Handler: d.handler(), ReadHeaderTimeout: time.Second}
	go func() {
		if err := srv.Serve(l); err != nil && !errors.Is(err, http.ErrServerClosed) {
			t.Error(err)
		}
	}()
	defer func() {
		if err := srv.Close(); err != nil {
			t.Error(err)
		}
	}()
	e, err := NewWithHost("unix://" + sock)
	if err != nil {
		t.Fatal(err)
	}
	if ok, err := e.Running(context.Background(), "c"); err != nil || ok {
		t.Fatalf("running: %v %v", ok, err)
	}
	if err := e.Start(context.Background(), "c"); err != nil {
		t.Fatal(err)
	}
}

func TestNewRejectsBadHost(t *testing.T) {
	if _, err := NewWithHost("ftp://x"); err == nil {
		t.Fatal("expected scheme error")
	}
	if _, err := NewWithHost("::bad"); err == nil {
		t.Fatal("expected parse error")
	}
	t.Setenv("DOCKER_HOST", "")
	e, err := New()
	if err != nil {
		t.Fatal(err)
	}
	if e.base != "http://docker/v1.43" {
		t.Fatalf("base = %s", e.base)
	}
}
