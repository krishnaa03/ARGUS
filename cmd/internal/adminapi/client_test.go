package adminapi

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"
)

type fakeAdmin struct {
	mu     sync.Mutex
	active *Status
}

func (f *fakeAdmin) handler(token string) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+token {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		f.mu.Lock()
		defer f.mu.Unlock()
		switch r.Method {
		case http.MethodPost:
			if f.active != nil {
				w.WriteHeader(http.StatusConflict)
				return
			}
			var body struct {
				Kind   string         `json:"kind"`
				Params map[string]any `json:"params"`
			}
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			f.active = &Status{Kind: &body.Kind, Params: body.Params, StartedAt: time.Now()}
			if err := json.NewEncoder(w).Encode(f.active); err != nil {
				return
			}
		case http.MethodDelete:
			cleared := f.active != nil
			f.active = nil
			if err := json.NewEncoder(w).Encode(map[string]bool{"cleared": cleared}); err != nil {
				return
			}
		default:
			if f.active == nil {
				if _, err := w.Write([]byte(`{"kind":null}`)); err != nil {
					return
				}
				return
			}
			if err := json.NewEncoder(w).Encode(f.active); err != nil {
				return
			}
		}
	})
}

func TestInjectStatusClear(t *testing.T) {
	fake := &fakeAdmin{}
	srv := httptest.NewServer(fake.handler("tok"))
	defer srv.Close()
	c := New(srv.URL, "tok")
	ctx := context.Background()
	st, err := c.Status(ctx)
	if err != nil || st.Active() {
		t.Fatalf("idle status: %+v %v", st, err)
	}
	st, err = c.Inject(ctx, "cpu_spike", map[string]any{"workers": 4})
	if err != nil || !st.Active() || *st.Kind != "cpu_spike" {
		t.Fatalf("inject: %+v %v", st, err)
	}
	if _, err := c.Inject(ctx, "cpu_spike", nil); err == nil {
		t.Fatal("expected conflict")
	}
	st, err = c.Status(ctx)
	if err != nil || !st.Active() || st.Params["workers"].(float64) != 4 {
		t.Fatalf("status: %+v %v", st, err)
	}
	cleared, err := c.Clear(ctx)
	if err != nil || !cleared {
		t.Fatalf("clear: %v %v", cleared, err)
	}
	cleared, err = c.Clear(ctx)
	if err != nil || cleared {
		t.Fatalf("second clear: %v %v", cleared, err)
	}
	if _, err := New(srv.URL, "wrong").Status(ctx); err == nil {
		t.Fatal("expected auth error")
	}
	if _, err := New("http://127.0.0.1:1", "tok").Status(ctx); err == nil {
		t.Fatal("expected transport error")
	}
}
