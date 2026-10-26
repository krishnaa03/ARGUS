package toxiproxy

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
	HTTP    *http.Client
}

func New(baseURL string) *Client {
	return &Client{BaseURL: baseURL, HTTP: &http.Client{Timeout: 5 * time.Second}}
}

type Toxic struct {
	Name       string         `json:"name"`
	Type       string         `json:"type"`
	Stream     string         `json:"stream"`
	Toxicity   float64        `json:"toxicity"`
	Attributes map[string]any `json:"attributes"`
}

type Proxy struct {
	Name     string  `json:"name"`
	Listen   string  `json:"listen"`
	Upstream string  `json:"upstream"`
	Enabled  bool    `json:"enabled"`
	Toxics   []Toxic `json:"toxics"`
}

func (c *Client) do(ctx context.Context, method, path string, body any, out any) (int, error) {
	var reader io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return 0, fmt.Errorf("encode toxiproxy request: %w", err)
		}
		reader = bytes.NewReader(raw)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.BaseURL+path, reader)
	if err != nil {
		return 0, fmt.Errorf("build toxiproxy request: %w", err)
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := c.HTTP.Do(req)
	if err != nil {
		return 0, fmt.Errorf("toxiproxy %s %s: %w", method, path, err)
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if closeErr := resp.Body.Close(); closeErr != nil && err == nil {
		err = closeErr
	}
	if err != nil {
		return resp.StatusCode, fmt.Errorf("read toxiproxy response: %w", err)
	}
	if resp.StatusCode >= http.StatusBadRequest {
		return resp.StatusCode, fmt.Errorf("toxiproxy %s %s: status %d: %s", method, path, resp.StatusCode, bytes.TrimSpace(raw))
	}
	if out != nil && len(raw) > 0 {
		if err := json.Unmarshal(raw, out); err != nil {
			return resp.StatusCode, fmt.Errorf("decode toxiproxy response: %w", err)
		}
	}
	return resp.StatusCode, nil
}

func (c *Client) Proxies(ctx context.Context) (map[string]Proxy, error) {
	var out map[string]Proxy
	if _, err := c.do(ctx, http.MethodGet, "/proxies", nil, &out); err != nil {
		return nil, err
	}
	return out, nil
}

func (c *Client) Proxy(ctx context.Context, name string) (Proxy, error) {
	var out Proxy
	if _, err := c.do(ctx, http.MethodGet, "/proxies/"+name, nil, &out); err != nil {
		return Proxy{}, err
	}
	return out, nil
}

func (c *Client) AddToxic(ctx context.Context, proxy string, toxic Toxic) error {
	if toxic.Toxicity == 0 {
		toxic.Toxicity = 1
	}
	if toxic.Stream == "" {
		toxic.Stream = "downstream"
	}
	_, err := c.do(ctx, http.MethodPost, "/proxies/"+proxy+"/toxics", toxic, nil)
	return err
}

func (c *Client) RemoveToxic(ctx context.Context, proxy, toxic string) error {
	status, err := c.do(ctx, http.MethodDelete, "/proxies/"+proxy+"/toxics/"+toxic, nil, nil)
	if status == http.StatusNotFound {
		return nil
	}
	return err
}

func (c *Client) RemoveAllToxics(ctx context.Context, proxy string) (int, error) {
	p, err := c.Proxy(ctx, proxy)
	if err != nil {
		return 0, err
	}
	removed := 0
	for _, t := range p.Toxics {
		if err := c.RemoveToxic(ctx, proxy, t.Name); err != nil {
			return removed, err
		}
		removed++
	}
	return removed, nil
}

func LatencyToxic(name string, latencyMs, jitterMs int) Toxic {
	return Toxic{Name: name, Type: "latency", Stream: "downstream", Toxicity: 1, Attributes: map[string]any{"latency": latencyMs, "jitter": jitterMs}}
}

func TimeoutToxic(name string) Toxic {
	return Toxic{Name: name, Type: "timeout", Stream: "downstream", Toxicity: 1, Attributes: map[string]any{"timeout": 0}}
}
