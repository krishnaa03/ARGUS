package orders

import (
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/go-chi/chi/v5"

	"github.com/KrishnaSaraf03/ARGUS/services/internal/clients"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/metrics"
)

type fakeDeps struct {
	inventory   *httptest.Server
	payments    *httptest.Server
	reserveCode int32
	chargeCode  int32
	releases    atomic.Int32
	reserves    atomic.Int32
}

func newDeps(t *testing.T) *fakeDeps {
	t.Helper()
	d := &fakeDeps{reserveCode: http.StatusOK, chargeCode: http.StatusCreated}
	d.inventory = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/reserve":
			d.reserves.Add(1)
			w.WriteHeader(int(atomic.LoadInt32(&d.reserveCode)))
			if _, err := w.Write([]byte(`{"sku":"sku-001","qty":5}`)); err != nil {
				return
			}
		case "/release":
			d.releases.Add(1)
			w.WriteHeader(http.StatusOK)
			if _, err := w.Write([]byte(`{"sku":"sku-001","qty":6}`)); err != nil {
				return
			}
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	d.payments = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(int(atomic.LoadInt32(&d.chargeCode)))
		if _, err := w.Write([]byte(`{"id":"pay-1","status":"captured"}`)); err != nil {
			return
		}
	}))
	t.Cleanup(func() {
		d.inventory.Close()
		d.payments.Close()
	})
	return d
}

func newService(d *fakeDeps) (*Service, *MemStore) {
	m := metrics.New()
	store := NewMemStore()
	svc := &Service{
		Store:     store,
		Inventory: clients.New("inventory", d.inventory.URL, 500*time.Millisecond, m),
		Payments:  clients.New("payments", d.payments.URL, 500*time.Millisecond, m),
		Log:       slog.New(slog.NewTextHandler(io.Discard, nil)),
		Now:       time.Now,
	}
	return svc, store
}

func call(t *testing.T, r http.Handler, method, path, body string) (int, map[string]any) {
	t.Helper()
	rec := httptest.NewRecorder()
	r.ServeHTTP(rec, httptest.NewRequest(method, path, strings.NewReader(body)))
	var out map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
		t.Fatalf("bad json %q: %v", rec.Body.String(), err)
	}
	return rec.Code, out
}

func router(svc *Service) chi.Router {
	r := chi.NewRouter()
	Register(r, svc)
	return r
}

func TestHappyPath(t *testing.T) {
	d := newDeps(t)
	svc, _ := newService(d)
	r := router(svc)
	code, out := call(t, r, http.MethodPost, "/orders", `{"sku":"sku-001","qty":2}`)
	if code != http.StatusCreated || out["status"] != "confirmed" || out["payment_id"] != "pay-1" {
		t.Fatalf("create: %d %v", code, out)
	}
	if out["amount_paise"].(float64) != float64(UnitPricePaise("sku-001")*2) {
		t.Fatalf("amount: %v", out["amount_paise"])
	}
	id := out["id"].(string)
	code, out = call(t, r, http.MethodGet, "/orders/"+id, "")
	if code != http.StatusOK || out["sku"] != "sku-001" {
		t.Fatalf("get: %d %v", code, out)
	}
	if code, _ = call(t, r, http.MethodGet, "/orders/missing", ""); code != http.StatusNotFound {
		t.Fatalf("missing: %d", code)
	}
	if d.releases.Load() != 0 {
		t.Fatal("unexpected release")
	}
}

func TestInventoryConflict(t *testing.T) {
	d := newDeps(t)
	atomic.StoreInt32(&d.reserveCode, http.StatusConflict)
	svc, _ := newService(d)
	code, _ := call(t, router(svc), http.MethodPost, "/orders", `{"sku":"sku-001","qty":2}`)
	if code != http.StatusConflict {
		t.Fatalf("conflict: %d", code)
	}
}

func TestInventoryDownIs502(t *testing.T) {
	d := newDeps(t)
	atomic.StoreInt32(&d.reserveCode, http.StatusInternalServerError)
	svc, _ := newService(d)
	code, out := call(t, router(svc), http.MethodPost, "/orders", `{"sku":"sku-001","qty":2}`)
	if code != http.StatusBadGateway || !strings.Contains(out["detail"].(string), "inventory") {
		t.Fatalf("down: %d %v", code, out)
	}
	d.inventory.Close()
	if code, _ = call(t, router(svc), http.MethodPost, "/orders", `{"sku":"sku-001","qty":2}`); code != http.StatusBadGateway {
		t.Fatalf("unreachable: %d", code)
	}
}

func TestPaymentFailureReleasesStock(t *testing.T) {
	d := newDeps(t)
	atomic.StoreInt32(&d.chargeCode, http.StatusInternalServerError)
	svc, _ := newService(d)
	code, _ := call(t, router(svc), http.MethodPost, "/orders", `{"sku":"sku-001","qty":2}`)
	if code != http.StatusBadGateway {
		t.Fatalf("payment failure: %d", code)
	}
	if d.releases.Load() != 1 {
		t.Fatalf("releases = %d", d.releases.Load())
	}
	atomic.StoreInt32(&d.chargeCode, http.StatusBadRequest)
	if code, _ = call(t, router(svc), http.MethodPost, "/orders", `{"sku":"sku-001","qty":2}`); code != http.StatusBadGateway {
		t.Fatalf("payment 400: %d", code)
	}
	if d.releases.Load() != 2 {
		t.Fatalf("releases = %d", d.releases.Load())
	}
}

func TestStoreFailureReleasesStock(t *testing.T) {
	d := newDeps(t)
	svc, store := newService(d)
	store.Fail = errors.New("db down")
	code, _ := call(t, router(svc), http.MethodPost, "/orders", `{"sku":"sku-001","qty":2}`)
	if code != http.StatusServiceUnavailable || d.releases.Load() != 1 {
		t.Fatalf("store failure: %d releases %d", code, d.releases.Load())
	}
	if code, _ = call(t, router(svc), http.MethodGet, "/orders/x", ""); code != http.StatusServiceUnavailable {
		t.Fatalf("get with store down: %d", code)
	}
}

func TestValidation(t *testing.T) {
	d := newDeps(t)
	svc, _ := newService(d)
	r := router(svc)
	for _, body := range []string{`{"sku":"","qty":1}`, `{"sku":"a","qty":11}`, `{"sku":"a","qty":0}`, `{"sku":"a"`, `{"sku":"a","qty":1,"extra":true}`} {
		if code, _ := call(t, r, http.MethodPost, "/orders", body); code != http.StatusBadRequest {
			t.Fatalf("body %s: %d", body, code)
		}
	}
	if d.reserves.Load() != 0 {
		t.Fatal("invalid requests must not reach inventory")
	}
}

func TestUnitPriceDeterministicAndBounded(t *testing.T) {
	for _, sku := range []string{"sku-001", "sku-020", "anything"} {
		p := UnitPricePaise(sku)
		if p < 19900 || p > 99900 || p != UnitPricePaise(sku) {
			t.Fatalf("price for %s = %d", sku, p)
		}
	}
	if len(Schema()) != 2 {
		t.Fatal("schema statements")
	}
}
