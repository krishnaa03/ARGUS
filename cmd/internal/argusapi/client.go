package argusapi

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"time"
)

type Client struct {
	BaseURL string
	HTTP    *http.Client
}

func New(baseURL string) *Client {
	return &Client{BaseURL: baseURL, HTTP: &http.Client{Timeout: 10 * time.Second}}
}

type Incident struct {
	ID         string   `json:"id"`
	Service    string   `json:"service"`
	State      string   `json:"state"`
	Severity   *string  `json:"severity"`
	Outcome    *string  `json:"outcome"`
	CauseClass *string  `json:"cause_class"`
	RunbookID  *string  `json:"runbook_id"`
	Confidence *float64 `json:"confidence"`
	NeedsHuman bool     `json:"needs_human"`
	OpenedAt   string   `json:"opened_at"`
	ClosedAt   *string  `json:"closed_at"`
}

type Proposal struct {
	ID          string   `json:"id"`
	IncidentID  string   `json:"incident_id"`
	Target      string   `json:"target"`
	CauseClass  string   `json:"cause_class"`
	RunbookID   string   `json:"runbook_id"`
	Confidence  float64  `json:"confidence"`
	BlastRadius *float64 `json:"blast_radius"`
	CreatedAt   string   `json:"created_at"`
}

func (c *Client) get(ctx context.Context, path string, query url.Values, out any) error {
	u := c.BaseURL + path
	if len(query) > 0 {
		u += "?" + query.Encode()
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
	if err != nil {
		return fmt.Errorf("build request: %w", err)
	}
	resp, err := c.HTTP.Do(req)
	if err != nil {
		return fmt.Errorf("GET %s: %w", path, err)
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 8<<20))
	if closeErr := resp.Body.Close(); closeErr != nil && err == nil {
		err = closeErr
	}
	if err != nil {
		return fmt.Errorf("read %s: %w", path, err)
	}
	if resp.StatusCode >= http.StatusBadRequest {
		return fmt.Errorf("GET %s: status %d: %s", path, resp.StatusCode, raw)
	}
	if err := json.Unmarshal(raw, out); err != nil {
		return fmt.Errorf("decode %s: %w", path, err)
	}
	return nil
}

func (c *Client) Incidents(ctx context.Context, state string, limit int) ([]Incident, error) {
	q := url.Values{}
	if state != "" {
		q.Set("state", state)
	}
	if limit > 0 {
		q.Set("limit", strconv.Itoa(limit))
	}
	var out []Incident
	if err := c.get(ctx, "/api/incidents", q, &out); err != nil {
		return nil, err
	}
	return out, nil
}

func (c *Client) Incident(ctx context.Context, id string) (json.RawMessage, error) {
	var out json.RawMessage
	if err := c.get(ctx, "/api/incidents/"+url.PathEscape(id), nil, &out); err != nil {
		return nil, err
	}
	return out, nil
}

func (c *Client) PendingProposals(ctx context.Context) ([]Proposal, error) {
	var out []Proposal
	if err := c.get(ctx, "/api/proposals/pending", nil, &out); err != nil {
		return nil, err
	}
	return out, nil
}

func (c *Client) Health(ctx context.Context) (json.RawMessage, error) {
	var out json.RawMessage
	if err := c.get(ctx, "/api/health", nil, &out); err != nil {
		return nil, err
	}
	return out, nil
}
