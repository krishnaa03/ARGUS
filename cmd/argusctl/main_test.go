package main

import (
	"bytes"
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

type fakePub struct {
	calls int
	last  []byte
}

func (f *fakePub) Publish(_ context.Context, _, _ string, payload []byte) error {
	f.calls++
	f.last = payload
	return nil
}

func newAPI(t *testing.T) {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/incidents":
			if _, err := w.Write([]byte(`[{"id":"3f2a9c1e-5b7d-4e8a-9c21-7d4e5f6a8b90","service":"orders","state":"proposed","severity":"sev2","needs_human":true,"opened_at":"2026-01-01T00:00:00Z","confidence":0.75}]`)); err != nil {
				return
			}
		case "/api/incidents/abc":
			if _, err := w.Write([]byte(`{"id":"abc","events":[{"to_state":"detected"}]}`)); err != nil {
				return
			}
		case "/api/proposals/pending":
			if _, err := w.Write([]byte(`[{"id":"p","incident_id":"i","target":"orders","cause_class":"cpu_spike","runbook_id":"clear_fault","confidence":0.5,"blast_radius":0.33,"created_at":"x"}]`)); err != nil {
				return
			}
		case "/api/health":
			if _, err := w.Write([]byte(`{"status":"ok"}`)); err != nil {
				return
			}
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	t.Cleanup(srv.Close)
	t.Setenv("ARGUS_API_URL", srv.URL)
}

func TestCommands(t *testing.T) {
	newAPI(t)
	pub := &fakePub{}
	var out bytes.Buffer
	if err := run([]string{"incidents"}, &out, pub); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(out.String(), "3f2a9c1e") || !strings.Contains(out.String(), "orders") || !strings.Contains(out.String(), "0.75") {
		t.Fatalf("incidents table: %s", out.String())
	}
	out.Reset()
	if err := run([]string{"incidents", "--pending"}, &out, pub); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(out.String(), "clear_fault") || !strings.Contains(out.String(), "0.33") {
		t.Fatalf("pending table: %s", out.String())
	}
	out.Reset()
	if err := run([]string{"incident", "abc"}, &out, pub); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(out.String(), `"to_state": "detected"`) {
		t.Fatalf("incident json: %s", out.String())
	}
	out.Reset()
	if err := run([]string{"health"}, &out, pub); err != nil {
		t.Fatal(err)
	}
	out.Reset()
	if err := run([]string{"approve", "3f2a9c1e-5b7d-4e8a-9c21-7d4e5f6a8b90", "--by", "k"}, &out, pub); err != nil {
		t.Fatal(err)
	}
	if pub.calls != 1 || !strings.Contains(string(pub.last), `"decision":"approve"`) || !strings.Contains(string(pub.last), `"decided_by":"human:k"`) {
		t.Fatalf("approve payload: %s", pub.last)
	}
	if err := run([]string{"reject", "3f2a9c1e-5b7d-4e8a-9c21-7d4e5f6a8b90", "--reason", "nope"}, &out, pub); err != nil {
		t.Fatal(err)
	}
	if pub.calls != 2 || !strings.Contains(string(pub.last), `"decision":"deny"`) || !strings.Contains(string(pub.last), `"reason":"nope"`) {
		t.Fatalf("reject payload: %s", pub.last)
	}
	if err := run([]string{"help"}, &out, pub); err != nil {
		t.Fatal(err)
	}
}

func TestErrors(t *testing.T) {
	newAPI(t)
	pub := &fakePub{}
	var out bytes.Buffer
	for _, args := range [][]string{nil, {"bogus"}, {"incident"}, {"incident", "missing"}, {"approve"}, {"approve", "not-a-uuid"}, {"incidents", "--bogus"}, {"approve", "3f2a9c1e-5b7d-4e8a-9c21-7d4e5f6a8b90", "--bogus"}} {
		if err := run(args, &out, pub); err == nil {
			t.Fatalf("expected error for %v", args)
		}
	}
	if pub.calls != 0 {
		t.Fatal("no decision should have been published")
	}
	if short("abc") != "abc" || short("3f2a9c1e-5b7d-4e8a-9c21-7d4e5f6a8b90") != "3f2a9c1e" {
		t.Fatal("short")
	}
}
