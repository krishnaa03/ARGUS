package clients

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"time"

	"github.com/KrishnaSaraf03/ARGUS/services/internal/httpserver"
	"github.com/KrishnaSaraf03/ARGUS/services/internal/metrics"
)

var ErrUnavailable = errors.New("downstream unavailable")

type StatusError struct {
	Dependency string
	Status     int
	Body       []byte
}

func (e *StatusError) Error() string {
	return fmt.Sprintf("%s responded %d", e.Dependency, e.Status)
}

type Client struct {
	Dependency string
	BaseURL    string
	HTTP       *http.Client
	Metrics    *metrics.Metrics
}

func New(dependency, baseURL string, timeout time.Duration, m *metrics.Metrics) *Client {
	return &Client{
		Dependency: dependency,
		BaseURL:    baseURL,
		HTTP:       &http.Client{Timeout: timeout},
		Metrics:    m,
	}
}

type Response struct {
	Status int
	Body   []byte
}

func (c *Client) Do(ctx context.Context, method, path string, in any) (Response, error) {
	var body io.Reader
	if in != nil {
		raw, err := json.Marshal(in)
		if err != nil {
			return Response{}, fmt.Errorf("encode %s request: %w", c.Dependency, err)
		}
		body = bytes.NewReader(raw)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.BaseURL+path, body)
	if err != nil {
		return Response{}, fmt.Errorf("build %s request: %w", c.Dependency, err)
	}
	if in != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if id := httpserver.RequestID(ctx); id != "" {
		req.Header.Set(httpserver.HeaderRequestID, id)
	}
	start := time.Now()
	resp, err := c.HTTP.Do(req)
	if err != nil {
		c.observe(false, start)
		return Response{}, fmt.Errorf("%w: %s: %w", ErrUnavailable, c.Dependency, err)
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if closeErr := resp.Body.Close(); closeErr != nil && err == nil {
		err = closeErr
	}
	if err != nil {
		c.observe(false, start)
		return Response{}, fmt.Errorf("%w: read %s response: %w", ErrUnavailable, c.Dependency, err)
	}
	ok := resp.StatusCode < http.StatusInternalServerError
	c.observe(ok, start)
	if !ok {
		return Response{Status: resp.StatusCode, Body: raw}, &StatusError{Dependency: c.Dependency, Status: resp.StatusCode, Body: raw}
	}
	return Response{Status: resp.StatusCode, Body: raw}, nil
}

func (c *Client) DoJSON(ctx context.Context, method, path string, in, out any) (int, error) {
	resp, err := c.Do(ctx, method, path, in)
	if err != nil {
		return resp.Status, err
	}
	if out != nil && len(resp.Body) > 0 && resp.Status < http.StatusBadRequest {
		if err := json.Unmarshal(resp.Body, out); err != nil {
			return resp.Status, fmt.Errorf("decode %s response: %w", c.Dependency, err)
		}
	}
	return resp.Status, nil
}

func (c *Client) observe(ok bool, start time.Time) {
	if c.Metrics != nil {
		c.Metrics.ObserveDownstream(c.Dependency, ok, time.Since(start))
	}
}
