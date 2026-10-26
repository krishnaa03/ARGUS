package main

import (
	"strings"
	"testing"
)

func TestRunRejectsBadInvocations(t *testing.T) {
	if err := run(nil); err == nil {
		t.Fatal("expected missing command error")
	}
	if err := run([]string{"bogus"}); err == nil {
		t.Fatal("expected unknown command error")
	}
	if err := run([]string{"inject", "bogus", "--target", "x"}); err == nil || !strings.Contains(err.Error(), "class") {
		t.Fatalf("expected class error, got %v", err)
	}
	if err := run([]string{"inject", "cpu_spike"}); err == nil || !strings.Contains(err.Error(), "--target") {
		t.Fatalf("expected target error, got %v", err)
	}
	if err := run([]string{"clear", "--target", "x", "--topology", "/nonexistent.yaml"}); err == nil {
		t.Fatal("expected topology error")
	}
	if err := run([]string{"status", "--bogus-flag"}); err == nil {
		t.Fatal("expected flag error")
	}
	if err := run([]string{"help"}); err != nil {
		t.Fatal(err)
	}
}

func TestEnvOr(t *testing.T) {
	t.Setenv("CHAOS_TEST_KEY", "")
	if envOr("CHAOS_TEST_KEY", "d") != "d" {
		t.Fatal("default not used")
	}
	t.Setenv("CHAOS_TEST_KEY", "v")
	if envOr("CHAOS_TEST_KEY", "d") != "v" {
		t.Fatal("env not used")
	}
}
