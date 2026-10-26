package inventory

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/go-chi/chi/v5"
	"github.com/redis/go-redis/v9"
)

func newStore(t *testing.T) (*Store, *miniredis.Miniredis) {
	t.Helper()
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() {
		if err := rdb.Close(); err != nil {
			t.Errorf("close redis client: %v", err)
		}
	})
	return NewStore(rdb), mr
}

func TestStoreSeedReserveReleaseTopUp(t *testing.T) {
	store, _ := newStore(t)
	ctx := context.Background()
	if err := store.Seed(ctx); err != nil {
		t.Fatal(err)
	}
	if err := store.Seed(ctx); err != nil {
		t.Fatal(err)
	}
	qty, err := store.Get(ctx, SKU(1))
	if err != nil || qty != SeedQty {
		t.Fatalf("seed qty = %d err %v", qty, err)
	}
	left, err := store.Reserve(ctx, SKU(1), 10)
	if err != nil || left != SeedQty-10 {
		t.Fatalf("reserve: %d %v", left, err)
	}
	if _, err := store.Reserve(ctx, "sku-none", 1); !errors.Is(err, ErrInsufficient) {
		t.Fatalf("expected insufficient, got %v", err)
	}
	if n, err := store.Release(ctx, SKU(1), 10); err != nil || n != SeedQty {
		t.Fatalf("release: %d %v", n, err)
	}
	if _, err := store.Reserve(ctx, SKU(2), SeedQty-100); err != nil {
		t.Fatal(err)
	}
	topped, err := store.TopUp(ctx)
	if err != nil || topped != 1 {
		t.Fatalf("topup = %d err %v", topped, err)
	}
	if qty, _ := store.Get(ctx, SKU(2)); qty != SeedQty {
		t.Fatalf("after topup qty = %d", qty)
	}
	if n, err := store.Restock(ctx, "sku-new", 5); err != nil || n != 5 {
		t.Fatalf("restock: %d %v", n, err)
	}
	if err := store.Ping(ctx); err != nil {
		t.Fatal(err)
	}
}

func TestRunTopUpStopsOnCancel(t *testing.T) {
	store, _ := newStore(t)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		store.RunTopUp(ctx, 5*time.Millisecond, func(error) {})
		close(done)
	}()
	time.Sleep(20 * time.Millisecond)
	cancel()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("top up loop did not stop")
	}
}

func TestStoreErrorsWhenRedisDown(t *testing.T) {
	store, mr := newStore(t)
	mr.Close()
	ctx := context.Background()
	if _, err := store.Get(ctx, "x"); err == nil {
		t.Fatal("expected error")
	}
	if _, err := store.Reserve(ctx, "x", 1); err == nil || errors.Is(err, ErrInsufficient) {
		t.Fatalf("expected transport error, got %v", err)
	}
	if err := store.Ping(ctx); err == nil {
		t.Fatal("expected ping error")
	}
	if _, err := store.TopUp(ctx); err == nil {
		t.Fatal("expected topup error")
	}
}

func newRouter(t *testing.T) (chi.Router, *Store) {
	t.Helper()
	store, _ := newStore(t)
	if err := store.Seed(context.Background()); err != nil {
		t.Fatal(err)
	}
	r := chi.NewRouter()
	Register(r, store)
	return r, store
}

func call(t *testing.T, r http.Handler, method, path, body string) (int, map[string]any) {
	t.Helper()
	req := httptest.NewRequest(method, path, strings.NewReader(body))
	rec := httptest.NewRecorder()
	r.ServeHTTP(rec, req)
	var out map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
		t.Fatalf("bad json %q: %v", rec.Body.String(), err)
	}
	return rec.Code, out
}

func TestHandlers(t *testing.T) {
	r, _ := newRouter(t)
	code, out := call(t, r, http.MethodGet, "/stock/sku-001", "")
	if code != 200 || out["qty"].(float64) != SeedQty {
		t.Fatalf("stock: %d %v", code, out)
	}
	code, out = call(t, r, http.MethodPost, "/reserve", `{"sku":"sku-001","qty":3}`)
	if code != 200 || out["qty"].(float64) != SeedQty-3 {
		t.Fatalf("reserve: %d %v", code, out)
	}
	if code, _ = call(t, r, http.MethodPost, "/reserve", `{"sku":"sku-zzz","qty":3}`); code != http.StatusConflict {
		t.Fatalf("insufficient: %d", code)
	}
	if code, _ = call(t, r, http.MethodPost, "/reserve", `{"sku":"","qty":3}`); code != http.StatusBadRequest {
		t.Fatalf("bad sku: %d", code)
	}
	if code, _ = call(t, r, http.MethodPost, "/reserve", `{"sku":"a","qty":0}`); code != http.StatusBadRequest {
		t.Fatalf("bad qty: %d", code)
	}
	if code, _ = call(t, r, http.MethodPost, "/reserve", `nope`); code != http.StatusBadRequest {
		t.Fatalf("bad json: %d", code)
	}
	code, out = call(t, r, http.MethodPost, "/release", `{"sku":"sku-001","qty":3}`)
	if code != 200 || out["qty"].(float64) != SeedQty {
		t.Fatalf("release: %d %v", code, out)
	}
	code, out = call(t, r, http.MethodPost, "/restock", `{"sku":"sku-new","qty":7}`)
	if code != 200 || out["qty"].(float64) != 7 {
		t.Fatalf("restock: %d %v", code, out)
	}
	if code, _ = call(t, r, http.MethodPost, "/restock", `{"sku":"sku-new"}`); code != http.StatusBadRequest {
		t.Fatalf("restock bad: %d", code)
	}
}

func TestHandlersWhenRedisDown(t *testing.T) {
	store, mr := newStore(t)
	r := chi.NewRouter()
	Register(r, store)
	mr.Close()
	if code, _ := call(t, r, http.MethodGet, "/stock/sku-001", ""); code != http.StatusServiceUnavailable {
		t.Fatalf("stock down: %d", code)
	}
	if code, _ := call(t, r, http.MethodPost, "/reserve", `{"sku":"sku-001","qty":1}`); code != http.StatusServiceUnavailable {
		t.Fatalf("reserve down: %d", code)
	}
	if code, _ := call(t, r, http.MethodPost, "/release", `{"sku":"sku-001","qty":1}`); code != http.StatusServiceUnavailable {
		t.Fatalf("release down: %d", code)
	}
}
