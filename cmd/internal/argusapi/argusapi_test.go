package argusapi

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestClientEndpoints(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/incidents":
			if r.URL.Query().Get("state") != "closed" || r.URL.Query().Get("limit") != "5" {
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			if _, err := w.Write([]byte(`[{"id":"i1","service":"orders","state":"closed","needs_human":false,"opened_at":"2026-01-01T00:00:00Z"}]`)); err != nil {
				return
			}
		case "/api/incidents/i1":
			if _, err := w.Write([]byte(`{"id":"i1","events":[]}`)); err != nil {
				return
			}
		case "/api/proposals/pending":
			if _, err := w.Write([]byte(`[{"id":"p1","incident_id":"i1","target":"orders","cause_class":"cpu_spike","runbook_id":"clear_fault","confidence":0.9}]`)); err != nil {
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
	defer srv.Close()
	c := New(srv.URL)
	ctx := context.Background()
	incidents, err := c.Incidents(ctx, "closed", 5)
	if err != nil || len(incidents) != 1 || incidents[0].Service != "orders" {
		t.Fatalf("incidents: %v %v", incidents, err)
	}
	raw, err := c.Incident(ctx, "i1")
	if err != nil || string(raw) != `{"id":"i1","events":[]}` {
		t.Fatalf("incident: %s %v", raw, err)
	}
	pending, err := c.PendingProposals(ctx)
	if err != nil || len(pending) != 1 || pending[0].RunbookID != "clear_fault" {
		t.Fatalf("pending: %v %v", pending, err)
	}
	if _, err := c.Health(ctx); err != nil {
		t.Fatal(err)
	}
	if _, err := c.Incident(ctx, "missing"); err == nil {
		t.Fatal("expected 404 error")
	}
	if _, err := New("http://127.0.0.1:1").Health(ctx); err == nil {
		t.Fatal("expected transport error")
	}
}

type fakePublisher struct {
	subject string
	msgID   string
	payload []byte
	err     error
}

func (f *fakePublisher) Publish(_ context.Context, subject, msgID string, payload []byte) error {
	f.subject, f.msgID, f.payload = subject, msgID, payload
	return f.err
}

func TestDecisionShapeMatchesSafetyDecisionModel(t *testing.T) {
	now := time.Date(2026, 10, 27, 12, 0, 0, 0, time.UTC)
	d, err := NewDecision("3f2a9c1e-5b7d-4e8a-9c21-7d4e5f6a8b90", "approve", "looks safe", "krishna", now)
	if err != nil {
		t.Fatal(err)
	}
	pub := &fakePublisher{}
	if err := PublishDecision(context.Background(), pub, d); err != nil {
		t.Fatal(err)
	}
	if pub.subject != DecisionSubject || pub.msgID != d.MsgID {
		t.Fatalf("publish: %s %s", pub.subject, pub.msgID)
	}
	var got map[string]any
	if err := json.Unmarshal(pub.payload, &got); err != nil {
		t.Fatal(err)
	}
	for _, key := range []string{"msg_id", "schema_version", "at", "source_agent", "incident_id", "decision", "reason", "blast_radius", "impacted", "decided_by"} {
		if _, ok := got[key]; !ok {
			t.Fatalf("payload missing %s: %s", key, pub.payload)
		}
	}
	if got["decided_by"] != "human:krishna" || got["schema_version"].(float64) != 1 || got["at"] != "2026-10-27T12:00:00Z" {
		t.Fatalf("payload: %s", pub.payload)
	}
	if _, err := NewDecision("not-a-uuid", "approve", "", "", now); err == nil {
		t.Fatal("expected uuid error")
	}
	if _, err := NewDecision("3f2a9c1e-5b7d-4e8a-9c21-7d4e5f6a8b90", "maybe", "", "", now); err == nil {
		t.Fatal("expected decision error")
	}
	d, _ = NewDecision("3f2a9c1e-5b7d-4e8a-9c21-7d4e5f6a8b90", "deny", "", "", now)
	if d.DecidedBy != "human:operator" {
		t.Fatalf("default by: %s", d.DecidedBy)
	}
	if err := (NatsPublisher{URL: "nats://127.0.0.1:1"}).Publish(context.Background(), "x", "y", nil); err == nil {
		t.Fatal("expected nats connect error")
	}
}
