package problem

import (
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestWriteProblem(t *testing.T) {
	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodGet, "/orders/1", nil)
	Write(rec, req, New(http.StatusNotFound, "not found", "no such order"))
	if rec.Code != http.StatusNotFound {
		t.Fatalf("status = %d", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); ct != ContentType {
		t.Fatalf("content-type = %q", ct)
	}
	var p Problem
	if err := json.Unmarshal(rec.Body.Bytes(), &p); err != nil {
		t.Fatal(err)
	}
	if p.Instance != "/orders/1" || p.Type != "about:blank" || p.Status != 404 {
		t.Fatalf("unexpected problem %+v", p)
	}
}

func TestWriteErrorFallback(t *testing.T) {
	rec := httptest.NewRecorder()
	req := httptest.NewRequest(http.MethodGet, "/x", nil)
	WriteError(rec, req, errors.New("boom"), http.StatusInternalServerError)
	if rec.Code != 500 || !strings.Contains(rec.Body.String(), "boom") {
		t.Fatalf("unexpected: %d %s", rec.Code, rec.Body.String())
	}
	rec = httptest.NewRecorder()
	WriteError(rec, req, New(http.StatusConflict, "conflict", "x"), http.StatusInternalServerError)
	if rec.Code != 409 {
		t.Fatalf("status = %d", rec.Code)
	}
}

func TestDecodeRejectsUnknownFields(t *testing.T) {
	req := httptest.NewRequest(http.MethodPost, "/", strings.NewReader(`{"a":1,"zzz":2}`))
	var dst struct {
		A int `json:"a"`
	}
	err := Decode(req, &dst)
	var p Problem
	if !errors.As(err, &p) || p.Status != http.StatusBadRequest {
		t.Fatalf("expected 400 problem, got %v", err)
	}
	req = httptest.NewRequest(http.MethodPost, "/", strings.NewReader(`{"a":3}`))
	if err := Decode(req, &dst); err != nil || dst.A != 3 {
		t.Fatalf("decode failed: %v %+v", err, dst)
	}
}

func TestProblemErrorAndWriteJSON(t *testing.T) {
	p := New(http.StatusConflict, "conflict", "already there")
	if p.Error() != "conflict: already there" {
		t.Fatalf("Error() = %q", p.Error())
	}
	rec := httptest.NewRecorder()
	WriteJSON(rec, http.StatusCreated, map[string]int{"n": 1})
	if rec.Code != http.StatusCreated || rec.Header().Get("Content-Type") != "application/json" || !strings.Contains(rec.Body.String(), `"n":1`) {
		t.Fatalf("WriteJSON: %d %q %s", rec.Code, rec.Header().Get("Content-Type"), rec.Body.String())
	}
}
