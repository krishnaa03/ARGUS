package payments

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/go-chi/chi/v5"
)

func setup() (chi.Router, *MemStore) {
	store := NewMemStore()
	r := chi.NewRouter()
	Register(r, store, func() time.Time { return time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC) })
	return r, store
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

func TestChargeAndGet(t *testing.T) {
	r, _ := setup()
	code, out := call(t, r, http.MethodPost, "/charge", `{"order_id":"o1","amount_paise":1999}`)
	if code != http.StatusCreated || out["status"] != "captured" {
		t.Fatalf("charge: %d %v", code, out)
	}
	id := out["id"].(string)
	code, out = call(t, r, http.MethodGet, "/payments/"+id, "")
	if code != http.StatusOK || out["order_id"] != "o1" || out["amount_paise"].(float64) != 1999 {
		t.Fatalf("get: %d %v", code, out)
	}
	if code, _ = call(t, r, http.MethodGet, "/payments/missing", ""); code != http.StatusNotFound {
		t.Fatalf("missing: %d", code)
	}
}

func TestChargeValidation(t *testing.T) {
	r, _ := setup()
	for _, body := range []string{`{"order_id":"","amount_paise":1}`, `{"order_id":"o","amount_paise":0}`, `{"order_id":"o","amount_paise":1,"x":1}`, `nope`} {
		if code, _ := call(t, r, http.MethodPost, "/charge", body); code != http.StatusBadRequest {
			t.Fatalf("body %s: %d", body, code)
		}
	}
}

func TestStoreFailure(t *testing.T) {
	r, store := setup()
	store.Fail = errors.New("db down")
	if code, _ := call(t, r, http.MethodPost, "/charge", `{"order_id":"o1","amount_paise":1}`); code != http.StatusServiceUnavailable {
		t.Fatalf("charge down: %d", code)
	}
	if code, _ := call(t, r, http.MethodGet, "/payments/x", ""); code != http.StatusServiceUnavailable {
		t.Fatalf("get down: %d", code)
	}
}

func TestSchemaStatements(t *testing.T) {
	if len(Schema()) != 2 || !strings.Contains(Schema()[0], "CREATE TABLE IF NOT EXISTS payments") {
		t.Fatalf("unexpected schema: %v", Schema())
	}
}
