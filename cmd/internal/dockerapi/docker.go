package dockerapi

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"
)

var ErrNotFound = errors.New("container not found")

const apiVersion = "v1.43"

type Containers interface {
	Kill(ctx context.Context, name string) error
	Start(ctx context.Context, name string) error
	Restart(ctx context.Context, name string) error
	Running(ctx context.Context, name string) (bool, error)
	Close() error
}

type Engine struct {
	base string
	http *http.Client
}

func New() (*Engine, error) {
	return NewWithHost(os.Getenv("DOCKER_HOST"))
}

func NewWithHost(host string) (*Engine, error) {
	if host == "" {
		host = "unix:///var/run/docker.sock"
	}
	u, err := url.Parse(host)
	if err != nil {
		return nil, fmt.Errorf("parse DOCKER_HOST %q: %w", host, err)
	}
	transport := &http.Transport{}
	base := "http://docker/" + apiVersion
	switch u.Scheme {
	case "unix":
		path := u.Path
		transport.DialContext = func(ctx context.Context, _, _ string) (net.Conn, error) {
			var d net.Dialer
			return d.DialContext(ctx, "unix", path)
		}
	case "tcp", "http":
		base = "http://" + u.Host + "/" + apiVersion
	case "https":
		base = "https://" + u.Host + "/" + apiVersion
	default:
		return nil, fmt.Errorf("unsupported DOCKER_HOST scheme %q", u.Scheme)
	}
	return &Engine{base: base, http: &http.Client{Transport: transport, Timeout: 30 * time.Second}}, nil
}

func (e *Engine) do(ctx context.Context, method, path string, out any) error {
	req, err := http.NewRequestWithContext(ctx, method, e.base+path, http.NoBody)
	if err != nil {
		return fmt.Errorf("build docker request: %w", err)
	}
	resp, err := e.http.Do(req)
	if err != nil {
		return fmt.Errorf("docker %s %s: %w", method, path, err)
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if closeErr := resp.Body.Close(); closeErr != nil && err == nil {
		err = closeErr
	}
	if err != nil {
		return fmt.Errorf("read docker response: %w", err)
	}
	switch {
	case resp.StatusCode == http.StatusNotFound:
		return ErrNotFound
	case resp.StatusCode == http.StatusNotModified:
		return nil
	case resp.StatusCode >= http.StatusBadRequest:
		return fmt.Errorf("docker %s %s: status %d: %s", method, path, resp.StatusCode, strings.TrimSpace(string(raw)))
	}
	if out != nil && len(raw) > 0 {
		if err := json.Unmarshal(raw, out); err != nil {
			return fmt.Errorf("decode docker response: %w", err)
		}
	}
	return nil
}

func (e *Engine) Kill(ctx context.Context, name string) error {
	if err := e.do(ctx, http.MethodPost, "/containers/"+url.PathEscape(name)+"/kill?signal=SIGKILL", nil); err != nil {
		return fmt.Errorf("kill %s: %w", name, err)
	}
	return nil
}

func (e *Engine) Start(ctx context.Context, name string) error {
	if err := e.do(ctx, http.MethodPost, "/containers/"+url.PathEscape(name)+"/start", nil); err != nil {
		return fmt.Errorf("start %s: %w", name, err)
	}
	return nil
}

func (e *Engine) Restart(ctx context.Context, name string) error {
	if err := e.do(ctx, http.MethodPost, "/containers/"+url.PathEscape(name)+"/restart?t=10", nil); err != nil {
		return fmt.Errorf("restart %s: %w", name, err)
	}
	return nil
}

func (e *Engine) Running(ctx context.Context, name string) (bool, error) {
	var info struct {
		State struct {
			Running bool `json:"Running"`
		} `json:"State"`
	}
	if err := e.do(ctx, http.MethodGet, "/containers/"+url.PathEscape(name)+"/json", &info); err != nil {
		return false, fmt.Errorf("inspect %s: %w", name, err)
	}
	return info.State.Running, nil
}

func (e *Engine) Close() error {
	e.http.CloseIdleConnections()
	return nil
}

type Fake struct {
	State map[string]bool
	Fail  error
	Calls []string
}

func NewFake(running ...string) *Fake {
	f := &Fake{State: map[string]bool{}}
	for _, name := range running {
		f.State[name] = true
	}
	return f
}

func (f *Fake) record(op, name string) error {
	f.Calls = append(f.Calls, op+":"+name)
	if f.Fail != nil {
		return f.Fail
	}
	if _, ok := f.State[name]; !ok {
		return fmt.Errorf("%s %s: %w", op, name, ErrNotFound)
	}
	return nil
}

func (f *Fake) Kill(_ context.Context, name string) error {
	if err := f.record("kill", name); err != nil {
		return err
	}
	f.State[name] = false
	return nil
}

func (f *Fake) Start(_ context.Context, name string) error {
	if err := f.record("start", name); err != nil {
		return err
	}
	f.State[name] = true
	return nil
}

func (f *Fake) Restart(_ context.Context, name string) error {
	if err := f.record("restart", name); err != nil {
		return err
	}
	f.State[name] = true
	return nil
}

func (f *Fake) Running(_ context.Context, name string) (bool, error) {
	if err := f.record("running", name); err != nil {
		return false, err
	}
	return f.State[name], nil
}

func (f *Fake) Close() error {
	return nil
}
