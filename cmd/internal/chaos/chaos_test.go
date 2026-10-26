package chaos

import (
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/KrishnaSaraf03/ARGUS/cmd/internal/adminapi"
	"github.com/KrishnaSaraf03/ARGUS/cmd/internal/dockerapi"
	"github.com/KrishnaSaraf03/ARGUS/cmd/internal/jsonl"
	"github.com/KrishnaSaraf03/ARGUS/cmd/internal/topology"
	"github.com/KrishnaSaraf03/ARGUS/cmd/internal/toxiproxy"
)

type world struct {
	mu       sync.Mutex
	fault    *adminapi.Status
	toxics   map[string][]toxiproxy.Toxic
	admin    *httptest.Server
	toxi     *httptest.Server
	docker   *dockerapi.Fake
	injector *Injector
	out      string
}

func newWorld(t *testing.T) *world {
	t.Helper()
	w := &world{toxics: map[string][]toxiproxy.Toxic{"gateway_orders": {}, "orders_inventory": {}, "orders_postgres": {}}}
	w.admin = httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer tok" {
			rw.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.mu.Lock()
		defer w.mu.Unlock()
		switch r.Method {
		case http.MethodPost:
			if w.fault != nil {
				rw.WriteHeader(http.StatusConflict)
				return
			}
			var body struct {
				Kind   string         `json:"kind"`
				Params map[string]any `json:"params"`
			}
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				rw.WriteHeader(http.StatusBadRequest)
				return
			}
			w.fault = &adminapi.Status{Kind: &body.Kind, Params: body.Params, StartedAt: time.Now()}
			if err := json.NewEncoder(rw).Encode(w.fault); err != nil {
				return
			}
		case http.MethodDelete:
			cleared := w.fault != nil
			w.fault = nil
			if err := json.NewEncoder(rw).Encode(map[string]bool{"cleared": cleared}); err != nil {
				return
			}
		default:
			if w.fault == nil {
				if _, err := rw.Write([]byte(`{"kind":null}`)); err != nil {
					return
				}
				return
			}
			if err := json.NewEncoder(rw).Encode(w.fault); err != nil {
				return
			}
		}
	}))
	mux := http.NewServeMux()
	mux.HandleFunc("GET /proxies/{name}", func(rw http.ResponseWriter, r *http.Request) {
		w.mu.Lock()
		defer w.mu.Unlock()
		toxics, ok := w.toxics[r.PathValue("name")]
		if !ok {
			rw.WriteHeader(http.StatusNotFound)
			return
		}
		if err := json.NewEncoder(rw).Encode(toxiproxy.Proxy{Name: r.PathValue("name"), Toxics: toxics}); err != nil {
			return
		}
	})
	mux.HandleFunc("POST /proxies/{name}/toxics", func(rw http.ResponseWriter, r *http.Request) {
		w.mu.Lock()
		defer w.mu.Unlock()
		var tx toxiproxy.Toxic
		if err := json.NewDecoder(r.Body).Decode(&tx); err != nil {
			rw.WriteHeader(http.StatusBadRequest)
			return
		}
		w.toxics[r.PathValue("name")] = append(w.toxics[r.PathValue("name")], tx)
		if err := json.NewEncoder(rw).Encode(tx); err != nil {
			return
		}
	})
	mux.HandleFunc("DELETE /proxies/{name}/toxics/{toxic}", func(rw http.ResponseWriter, r *http.Request) {
		w.mu.Lock()
		defer w.mu.Unlock()
		name := r.PathValue("name")
		kept := w.toxics[name][:0]
		for _, tx := range w.toxics[name] {
			if tx.Name != r.PathValue("toxic") {
				kept = append(kept, tx)
			}
		}
		w.toxics[name] = kept
		rw.WriteHeader(http.StatusNoContent)
	})
	w.toxi = httptest.NewServer(mux)
	t.Cleanup(func() {
		w.admin.Close()
		w.toxi.Close()
	})
	topo, err := topology.Parse([]byte(strings.ReplaceAll(`
gateway: api-gateway
toxiproxy_url: TOXI
services:
  api-gateway:
    container: c-gw
    url: ADMIN
    admin_url: ADMIN
    depends_on: [orders]
    downstream_proxies: {orders: gateway_orders}
  orders:
    container: c-orders
    url: ADMIN
    admin_url: ADMIN
    depends_on: [inventory, postgres]
    downstream_proxies: {inventory: orders_inventory, postgres: orders_postgres}
    datastore_proxy: orders_postgres
  inventory:
    container: c-inv
    url: ADMIN
    admin_url: ADMIN
proxies:
  gateway_orders: {listen: a, upstream: b}
  orders_inventory: {listen: a, upstream: b}
  orders_postgres: {listen: a, upstream: b}
`, "ADMIN", w.admin.URL)))
	if err != nil {
		t.Fatal(err)
	}
	w.docker = dockerapi.NewFake("c-gw", "c-orders", "c-inv")
	w.out = filepath.Join(t.TempDir(), "faults.jsonl")
	w.injector = &Injector{
		Topology:   topo,
		Containers: w.docker,
		Toxiproxy:  toxiproxy.New(w.toxi.URL),
		AdminToken: "tok",
		Out:        jsonl.New(w.out),
		RunID:      "run-1",
		Log:        slog.New(slog.NewTextHandler(io.Discard, nil)),
		Sleep:      func(context.Context, time.Duration) error { return nil },
	}
	return w
}

func (w *world) records(t *testing.T) []Record {
	t.Helper()
	raw, err := os.ReadFile(w.out)
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(string(raw)), "\n")
	out := make([]Record, 0, len(lines))
	for _, line := range lines {
		var r Record
		if err := json.Unmarshal([]byte(line), &r); err != nil {
			t.Fatalf("bad line %q: %v", line, err)
		}
		out = append(out, r)
	}
	return out
}

func TestInjectEveryClassAndClear(t *testing.T) {
	w := newWorld(t)
	ctx := context.Background()
	for _, class := range Classes {
		rec, err := w.injector.Inject(ctx, InjectOptions{Class: class, Target: "orders", Duration: time.Second})
		if err != nil {
			t.Fatalf("%s: %v", class, err)
		}
		if rec.FaultID == nil || rec.ClearedAt == nil || *rec.ClearedBy != ClearedByChaosctl || rec.RunID != "run-1" {
			t.Fatalf("%s record: %+v", class, rec)
		}
		status, err := w.injector.Status(ctx, "orders")
		if err != nil {
			t.Fatal(err)
		}
		for c, active := range status {
			if active {
				t.Fatalf("after %s, %s still active", class, c)
			}
		}
	}
	recs := w.records(t)
	if len(recs) != len(Classes) {
		t.Fatalf("records = %d", len(recs))
	}
	if recs[0].Class != ClassContainerKill || recs[0].Params["container"] != "c-orders" {
		t.Fatalf("first record: %+v", recs[0])
	}
	if recs[4].Params["proxy"] != "orders_inventory" || recs[5].Params["proxy"] != "orders_postgres" {
		t.Fatalf("proxy selection: %+v %+v", recs[4], recs[5])
	}
}

func TestInjectDetectsExternalClear(t *testing.T) {
	w := newWorld(t)
	w.injector.Sleep = func(context.Context, time.Duration) error {
		w.mu.Lock()
		defer w.mu.Unlock()
		w.fault = nil
		return nil
	}
	rec, err := w.injector.Inject(context.Background(), InjectOptions{Class: ClassErrorBurst, Target: "api-gateway", Duration: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	if rec.ClearedBy == nil || *rec.ClearedBy != ClearedByExternal {
		t.Fatalf("expected external clear, got %+v", rec)
	}
}

func TestInjectNoWaitAndStatus(t *testing.T) {
	w := newWorld(t)
	ctx := context.Background()
	rec, err := w.injector.Inject(ctx, InjectOptions{Class: ClassContainerKill, Target: "inventory", NoWait: true})
	if err != nil || rec.ClearedAt != nil {
		t.Fatalf("no-wait: %+v %v", rec, err)
	}
	status, err := w.injector.Status(ctx, "inventory")
	if err == nil {
		t.Fatal("inventory has no proxies, so proxy classes must report an error")
	}
	if !status[ClassContainerKill] {
		t.Fatal("container kill should be active")
	}
	clearRec, err := w.injector.Clear(ctx, ClassContainerKill, "inventory")
	if err != nil || clearRec.Event != "clear" || clearRec.FaultID != nil {
		t.Fatalf("clear: %+v %v", clearRec, err)
	}
	if running, _ := w.docker.Running(ctx, "c-inv"); !running {
		t.Fatal("container not restarted")
	}
	if _, err := w.injector.Clear(ctx, "", "orders"); err != nil {
		t.Fatalf("clear all: %v", err)
	}
	if len(w.records(t)) != 3 {
		t.Fatalf("records = %d", len(w.records(t)))
	}
}

func TestInjectErrors(t *testing.T) {
	w := newWorld(t)
	ctx := context.Background()
	if _, err := w.injector.Inject(ctx, InjectOptions{Class: "bogus", Target: "orders"}); err == nil {
		t.Fatal("expected unknown class")
	}
	if _, err := w.injector.Inject(ctx, InjectOptions{Class: ClassCPUSpike, Target: "nope"}); err == nil {
		t.Fatal("expected unknown target")
	}
	if _, err := w.injector.Clear(ctx, "bogus", "orders"); err == nil {
		t.Fatal("expected unknown class")
	}
	if _, err := w.injector.Inject(ctx, InjectOptions{Class: ClassLatencyInjection, Target: "inventory"}); err == nil {
		t.Fatal("expected no proxy error")
	}
	w.injector.AdminToken = "bad"
	if _, err := w.injector.Inject(ctx, InjectOptions{Class: ClassCPUSpike, Target: "orders"}); err == nil {
		t.Fatal("expected auth error")
	}
	if _, err := w.injector.Clear(ctx, "", "orders"); err == nil {
		t.Fatal("expected clear-all to surface the admin error")
	}
}
