package pgstore

import (
	"context"
	"io"
	"log/slog"
	"testing"
	"time"
)

func TestConnectGivesUpAfterDeadline(t *testing.T) {
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	_, err := Connect(ctx, "postgres://x:y@127.0.0.1:1/db?connect_timeout=1", log, 10*time.Millisecond)
	if err == nil {
		t.Fatal("expected connection failure")
	}
}

func TestConnectRejectsBadURL(t *testing.T) {
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	_, err := Connect(context.Background(), "::not a url::", log, 0)
	if err == nil {
		t.Fatal("expected parse failure")
	}
}
