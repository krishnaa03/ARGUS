package config

import (
	"strings"
	"testing"
	"time"
)

func TestLoaderDefaultsAndParsing(t *testing.T) {
	l := NewFromMap(map[string]string{
		"A_INT":  "42",
		"A_DUR":  "1500ms",
		"A_FLT":  "0.25",
		"A_STR":  " hello ",
		"A_PORT": "9999",
	})
	if got := l.Int("A_INT", 1); got != 42 {
		t.Fatalf("Int = %d", got)
	}
	if got := l.Int("MISSING", 7); got != 7 {
		t.Fatalf("Int default = %d", got)
	}
	if got := l.Duration("A_DUR", time.Second); got != 1500*time.Millisecond {
		t.Fatalf("Duration = %v", got)
	}
	if got := l.Float("A_FLT", 1); got != 0.25 {
		t.Fatalf("Float = %v", got)
	}
	if got := l.String("A_STR", "x"); got != "hello" {
		t.Fatalf("String = %q", got)
	}
	if got := l.Port("A_PORT", 1); got != 9999 {
		t.Fatalf("Port = %d", got)
	}
	if err := l.Err(); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
}

func TestLoaderAggregatesErrors(t *testing.T) {
	l := NewFromMap(map[string]string{
		"B_INT":  "abc",
		"B_DUR":  "-5s",
		"B_FLT":  "nan?",
		"B_PORT": "70000",
	})
	l.Int("B_INT", 0)
	l.Duration("B_DUR", time.Second)
	l.Float("B_FLT", 0)
	l.Port("B_PORT", 1)
	l.MustString("B_REQUIRED")
	err := l.Err()
	if err == nil {
		t.Fatal("expected error")
	}
	for _, key := range []string{"B_INT", "B_DUR", "B_FLT", "B_PORT", "B_REQUIRED"} {
		if !strings.Contains(err.Error(), key) {
			t.Fatalf("error missing %s: %v", key, err)
		}
	}
}

func TestLoadCommon(t *testing.T) {
	l := NewFromMap(map[string]string{"ADMIN_TOKEN": "t", "LOG_LEVEL": "DEBUG"})
	c := LoadCommon(l, "svc")
	if err := l.Err(); err != nil {
		t.Fatalf("unexpected: %v", err)
	}
	if c.Port != 8080 || c.AdminPort != 9090 || c.LogLevel != "debug" || c.ServiceName != "svc" {
		t.Fatalf("unexpected common: %+v", c)
	}
	if c.DownstreamTimeout != 2*time.Second {
		t.Fatalf("timeout = %v", c.DownstreamTimeout)
	}
	bad := NewFromMap(map[string]string{"ADMIN_TOKEN": "t", "LOG_LEVEL": "loud", "PORT": "9090"})
	LoadCommon(bad, "svc")
	err := bad.Err()
	if err == nil || !strings.Contains(err.Error(), "LOG_LEVEL") || !strings.Contains(err.Error(), "ADMIN_PORT") {
		t.Fatalf("expected level and port errors, got %v", err)
	}
	missing := NewFromMap(map[string]string{})
	LoadCommon(missing, "svc")
	if missing.Err() == nil {
		t.Fatal("expected missing ADMIN_TOKEN error")
	}
}
