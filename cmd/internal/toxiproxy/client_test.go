package toxiproxy

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
)

type fakeToxiproxy struct {
	mu     sync.Mutex
	toxics map[string][]Toxic
}

func (f *fakeToxiproxy) handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /proxies", func(w http.ResponseWriter, _ *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		out := map[string]Proxy{}
		for name, toxics := range f.toxics {
			out[name] = Proxy{Name: name, Enabled: true, Toxics: toxics}
		}
		if err := json.NewEncoder(w).Encode(out); err != nil {
			return
		}
	})
	mux.HandleFunc("GET /proxies/{name}", func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		name := r.PathValue("name")
		toxics, ok := f.toxics[name]
		if !ok {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		if err := json.NewEncoder(w).Encode(Proxy{Name: name, Enabled: true, Toxics: toxics}); err != nil {
			return
		}
	})
	mux.HandleFunc("POST /proxies/{name}/toxics", func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		name := r.PathValue("name")
		if _, ok := f.toxics[name]; !ok {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		var t Toxic
		if err := json.NewDecoder(r.Body).Decode(&t); err != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		for _, existing := range f.toxics[name] {
			if existing.Name == t.Name {
				w.WriteHeader(http.StatusConflict)
				return
			}
		}
		f.toxics[name] = append(f.toxics[name], t)
		if err := json.NewEncoder(w).Encode(t); err != nil {
			return
		}
	})
	mux.HandleFunc("DELETE /proxies/{name}/toxics/{toxic}", func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		defer f.mu.Unlock()
		name, toxic := r.PathValue("name"), r.PathValue("toxic")
		kept := f.toxics[name][:0]
		found := false
		for _, t := range f.toxics[name] {
			if t.Name == toxic {
				found = true
				continue
			}
			kept = append(kept, t)
		}
		f.toxics[name] = kept
		if !found {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		w.WriteHeader(http.StatusNoContent)
	})
	return mux
}

func TestToxicLifecycle(t *testing.T) {
	fake := &fakeToxiproxy{toxics: map[string][]Toxic{"orders_inventory": {}}}
	srv := httptest.NewServer(fake.handler())
	defer srv.Close()
	c := New(srv.URL)
	ctx := context.Background()
	proxies, err := c.Proxies(ctx)
	if err != nil || len(proxies) != 1 {
		t.Fatalf("proxies: %v %v", proxies, err)
	}
	if err := c.AddToxic(ctx, "orders_inventory", LatencyToxic("argus_latency", 800, 100)); err != nil {
		t.Fatal(err)
	}
	if err := c.AddToxic(ctx, "orders_inventory", LatencyToxic("argus_latency", 800, 100)); err == nil {
		t.Fatal("expected conflict error")
	}
	if err := c.AddToxic(ctx, "orders_inventory", TimeoutToxic("argus_timeout")); err != nil {
		t.Fatal(err)
	}
	p, err := c.Proxy(ctx, "orders_inventory")
	if err != nil || len(p.Toxics) != 2 || p.Toxics[0].Attributes["latency"].(float64) != 800 {
		t.Fatalf("proxy: %+v %v", p, err)
	}
	if err := c.RemoveToxic(ctx, "orders_inventory", "missing"); err != nil {
		t.Fatalf("removing a missing toxic must be a no-op: %v", err)
	}
	n, err := c.RemoveAllToxics(ctx, "orders_inventory")
	if err != nil || n != 2 {
		t.Fatalf("remove all: %d %v", n, err)
	}
	if _, err := c.RemoveAllToxics(ctx, "nope"); err == nil {
		t.Fatal("expected unknown proxy error")
	}
	if err := c.AddToxic(ctx, "nope", TimeoutToxic("x")); err == nil {
		t.Fatal("expected unknown proxy error")
	}
}

func TestClientTransportErrors(t *testing.T) {
	c := New("http://127.0.0.1:1")
	if _, err := c.Proxies(context.Background()); err == nil {
		t.Fatal("expected error")
	}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		if _, err := w.Write([]byte("{")); err != nil {
			return
		}
	}))
	defer srv.Close()
	if _, err := New(srv.URL).Proxies(context.Background()); err == nil {
		t.Fatal("expected decode error")
	}
}
