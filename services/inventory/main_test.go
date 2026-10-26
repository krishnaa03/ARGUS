package main

import (
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
)

func freePort(t *testing.T) string {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := l.Addr().(*net.TCPAddr).Port
	if err := l.Close(); err != nil {
		t.Fatal(err)
	}
	return strconv.Itoa(port)
}

func TestRunFailsFastOnMissingConfig(t *testing.T) {
	t.Setenv("ADMIN_TOKEN", "")
	t.Setenv("LOG_LEVEL", "loud")
	err := run()
	if err == nil || !strings.Contains(err.Error(), "config") {
		t.Fatalf("expected config error, got %v", err)
	}
}

func TestRunFailsWhenRedisUnreachable(t *testing.T) {
	t.Setenv("ADMIN_TOKEN", "t")
	t.Setenv("REDIS_ADDR", "127.0.0.1:1")
	t.Setenv("REDIS_CONNECT_WAIT", "10ms")
	err := run()
	if err == nil || !strings.Contains(err.Error(), "redis") {
		t.Fatalf("expected redis error, got %v", err)
	}
}

func TestRunServesUntilSignal(t *testing.T) {
	mr := miniredis.RunT(t)
	port, adminPort := freePort(t), freePort(t)
	t.Setenv("ADMIN_TOKEN", "t")
	t.Setenv("REDIS_ADDR", mr.Addr())
	t.Setenv("PORT", port)
	t.Setenv("ADMIN_PORT", adminPort)
	t.Setenv("TOPUP_INTERVAL", "50ms")
	done := make(chan error, 1)
	go func() { done <- run() }()
	var resp *http.Response
	var err error
	for i := 0; i < 100; i++ {
		resp, err = http.Get("http://127.0.0.1:" + port + "/stock/sku-001")
		if err == nil {
			break
		}
		time.Sleep(20 * time.Millisecond)
	}
	if err != nil {
		t.Fatalf("service never came up: %v", err)
	}
	if err := resp.Body.Close(); err != nil {
		t.Fatal(err)
	}
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("stock status = %d", resp.StatusCode)
	}
	if err := syscall.Kill(os.Getpid(), syscall.SIGTERM); err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("run returned error: %v", err)
		}
	case <-time.After(15 * time.Second):
		t.Fatal("service did not stop on SIGTERM")
	}
}
