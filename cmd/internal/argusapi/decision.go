package argusapi

import (
	"context"
	"encoding/json"
	"fmt"
	"time"

	"github.com/google/uuid"
	"github.com/nats-io/nats.go"
)

const DecisionSubject = "argus.incident.decision"

type Decision struct {
	MsgID         string   `json:"msg_id"`
	SchemaVersion int      `json:"schema_version"`
	At            string   `json:"at"`
	SourceAgent   string   `json:"source_agent"`
	IncidentID    string   `json:"incident_id"`
	Decision      string   `json:"decision"`
	Reason        string   `json:"reason"`
	BlastRadius   float64  `json:"blast_radius"`
	Impacted      []string `json:"impacted"`
	DecidedBy     string   `json:"decided_by"`
}

func NewDecision(incidentID, decision, reason, by string, now time.Time) (Decision, error) {
	if _, err := uuid.Parse(incidentID); err != nil {
		return Decision{}, fmt.Errorf("incident id must be a UUID: %w", err)
	}
	if decision != "approve" && decision != "deny" {
		return Decision{}, fmt.Errorf("decision must be approve or deny, got %q", decision)
	}
	if by == "" {
		by = "operator"
	}
	return Decision{
		MsgID:         uuid.NewString(),
		SchemaVersion: 1,
		At:            now.UTC().Format(time.RFC3339Nano),
		SourceAgent:   "argusctl",
		IncidentID:    incidentID,
		Decision:      decision,
		Reason:        reason,
		BlastRadius:   0,
		Impacted:      []string{},
		DecidedBy:     "human:" + by,
	}, nil
}

type Publisher interface {
	Publish(ctx context.Context, subject string, msgID string, payload []byte) error
}

type NatsPublisher struct {
	URL string
}

func (p NatsPublisher) Publish(ctx context.Context, subject, msgID string, payload []byte) error {
	nc, err := nats.Connect(p.URL, nats.Name("argusctl"), nats.Timeout(5*time.Second))
	if err != nil {
		return fmt.Errorf("connect nats %s: %w", p.URL, err)
	}
	defer nc.Close()
	js, err := nc.JetStream()
	if err != nil {
		return fmt.Errorf("jetstream: %w", err)
	}
	msg := nats.NewMsg(subject)
	msg.Data = payload
	msg.Header.Set(nats.MsgIdHdr, msgID)
	if _, err := js.PublishMsg(msg, nats.Context(ctx)); err != nil {
		return fmt.Errorf("publish %s: %w", subject, err)
	}
	return nil
}

func PublishDecision(ctx context.Context, pub Publisher, d Decision) error {
	raw, err := json.Marshal(d)
	if err != nil {
		return fmt.Errorf("encode decision: %w", err)
	}
	return pub.Publish(ctx, DecisionSubject, d.MsgID, raw)
}
