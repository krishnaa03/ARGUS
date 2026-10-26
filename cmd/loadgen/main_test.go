package main

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestRunValidatesFlags(t *testing.T) {
	if err := run([]string{"-rps", "0"}); err == nil {
		t.Fatal("expected validation error")
	}
	if err := run([]string{"-bogus"}); err == nil {
		t.Fatal("expected flag error")
	}
}

func TestRunShortDuration(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusCreated)
		if _, err := w.Write([]byte(`{"id":"x"}`)); err != nil {
			return
		}
	}))
	defer srv.Close()
	t.Setenv("GATEWAY_URL", srv.URL)
	if err := run([]string{"-duration", "100ms", "-rps", "50", "-report", "50ms"}); err != nil {
		t.Fatal(err)
	}
}
