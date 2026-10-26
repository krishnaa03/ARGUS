package adminapi

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"time"
)

type Client struct {
	BaseURL string
	Token   string
	HTTP    *http.Client
}

func New(baseURL, token string) *Client {
	return &Client{BaseURL: baseURL, Token: token, HTTP: &http.Client{Timeout: 5 * time.Second}}
}

type Status struct {
	Kind      *string        `json:"kind"`
	Params    map[string]any `json:"params"`
	StartedAt time.Time      `json:"started_at"`
}

func (s Status) Active() bool {
	return s.Kind != nil && *s.Kind != ""
}

func (c *Client) do(ctx context.Context, method string, body any, out any) error {
	var reader io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return fmt.Errorf("encode admin request: %w", err)
		}
		reader = bytes.NewReader(raw)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.BaseURL+"/admin/fault", reader)
	if err != nil {
		return fmt.Errorf("build admin request: %w", err)
	}
	req.Header.Set("Authorization", "Bearer "+c.Token)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := c.HTTP.Do(req)
	if err != nil {
		return fmt.Errorf("admin %s %s: %w", method, c.BaseURL, err)
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if closeErr := resp.Body.Close(); closeErr != nil && err == nil {
		err = closeErr
	}
	if err != nil {
		return fmt.Errorf("read admin response: %w", err)
	}
	if resp.StatusCode >= http.StatusBadRequest {
		return fmt.Errorf("admin %s %s: status %d: %s", method, c.BaseURL, resp.StatusCode, bytes.TrimSpace(raw))
	}
	if out != nil && len(raw) > 0 {
		if err := json.Unmarshal(raw, out); err != nil {
			return fmt.Errorf("decode admin response: %w", err)
		}
	}
	return nil
}

func (c *Client) Inject(ctx context.Context, kind string, params map[string]any) (Status, error) {
	var st Status
	err := c.do(ctx, http.MethodPost, map[string]any{"kind": kind, "params": params}, &st)
	return st, err
}

func (c *Client) Clear(ctx context.Context) (bool, error) {
	var out struct {
		Cleared bool `json:"cleared"`
	}
	err := c.do(ctx, http.MethodDelete, nil, &out)
	return out.Cleared, err
}

func (c *Client) Status(ctx context.Context) (Status, error) {
	var st Status
	err := c.do(ctx, http.MethodGet, nil, &st)
	return st, err
}
