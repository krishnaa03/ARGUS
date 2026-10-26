package admin

import (
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/KrishnaSaraf03/ARGUS/services/internal/faults"
)

func newServer(t *testing.T) *httptest.Server {
	t.Helper()
	engine := faults.New(nil)
	srv := httptest.NewServer(NewRouter("secret", engine, slog.New(slog.NewTextHandler(io.Discard, nil))))
	t.Cleanup(func() {
		engine.Clear()
		srv.Close()
	})
	return srv
}

func do(t *testing.T, srv *httptest.Server, method, token, body string) (int, map[string]any) {
	t.Helper()
	req, err := http.NewRequest(method, srv.URL+"/admin/fault", strings.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	resp, err := srv.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if err := resp.Body.Close(); err != nil {
			t.Errorf("close body: %v", err)
		}
	}()
	var out map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		t.Fatal(err)
	}
	return resp.StatusCode, out
}

func TestAdminAuth(t *testing.T) {
	srv := newServer(t)
	if code, _ := do(t, srv, http.MethodGet, "", ""); code != http.StatusUnauthorized {
		t.Fatalf("no token: %d", code)
	}
	if code, _ := do(t, srv, http.MethodGet, "wrong", ""); code != http.StatusUnauthorized {
		t.Fatalf("wrong token: %d", code)
	}
	if code, out := do(t, srv, http.MethodGet, "secret", ""); code != http.StatusOK || out["kind"] != nil {
		t.Fatalf("idle status: %d %v", code, out)
	}
}

func TestAdminLifecycle(t *testing.T) {
	srv := newServer(t)
	code, out := do(t, srv, http.MethodPost, "secret", `{"kind":"error_burst","params":{"fraction":0.5}}`)
	if code != http.StatusOK || out["kind"] != "error_burst" {
		t.Fatalf("inject: %d %v", code, out)
	}
	if code, _ = do(t, srv, http.MethodPost, "secret", `{"kind":"slow_handler"}`); code != http.StatusConflict {
		t.Fatalf("second inject: %d", code)
	}
	if code, out = do(t, srv, http.MethodGet, "secret", ""); code != http.StatusOK || out["kind"] != "error_burst" {
		t.Fatalf("status: %d %v", code, out)
	}
	if code, out = do(t, srv, http.MethodDelete, "secret", ""); code != http.StatusOK || out["cleared"] != true {
		t.Fatalf("clear: %d %v", code, out)
	}
	if code, out = do(t, srv, http.MethodDelete, "secret", ""); code != http.StatusOK || out["cleared"] != false {
		t.Fatalf("second clear: %d %v", code, out)
	}
	if code, _ = do(t, srv, http.MethodPost, "secret", `{"kind":"nope"}`); code != http.StatusBadRequest {
		t.Fatalf("unknown kind: %d", code)
	}
	if code, _ = do(t, srv, http.MethodPost, "secret", `{"kind":"cpu_spike","params":{"workers":999}}`); code != http.StatusBadRequest {
		t.Fatalf("bad params: %d", code)
	}
	if code, _ = do(t, srv, http.MethodPost, "secret", `{not json`); code != http.StatusBadRequest {
		t.Fatalf("bad json: %d", code)
	}
}
