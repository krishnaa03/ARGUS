package main

import (
	"strings"
	"testing"
)

func TestRunFailsFastOnMissingConfig(t *testing.T) {
	t.Setenv("ADMIN_TOKEN", "")
	t.Setenv("DATABASE_URL", "")
	err := run()
	if err == nil || !strings.Contains(err.Error(), "config") {
		t.Fatalf("expected config error, got %v", err)
	}
}

func TestRunFailsWhenDatabaseUnreachable(t *testing.T) {
	t.Setenv("ADMIN_TOKEN", "t")
	t.Setenv("DATABASE_URL", "postgres://u:p@127.0.0.1:1/db?connect_timeout=1")
	t.Setenv("INVENTORY_URL", "http://127.0.0.1:1")
	t.Setenv("PAYMENTS_URL", "http://127.0.0.1:1")
	t.Setenv("PG_CONNECT_WAIT", "10ms")
	err := run()
	if err == nil || !strings.Contains(err.Error(), "postgres") {
		t.Fatalf("expected postgres error, got %v", err)
	}
}
