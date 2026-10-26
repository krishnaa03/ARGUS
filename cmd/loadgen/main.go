package main

import (
	"context"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/KrishnaSaraf03/ARGUS/cmd/internal/load"
)

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, "loadgen:", err)
		os.Exit(1)
	}
}

func run(args []string) error {
	fs := flag.NewFlagSet("loadgen", flag.ContinueOnError)
	gateway := fs.String("gateway", envOr("GATEWAY_URL", "http://localhost:8080"), "gateway base url")
	rps := fs.Float64("rps", 20, "requests per second")
	duration := fs.Duration("duration", 0, "how long to run (0 = forever)")
	skus := fs.Int("skus", 20, "number of distinct skus")
	workers := fs.Int("workers", 16, "concurrent workers")
	report := fs.Duration("report", 10*time.Second, "summary interval")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *rps <= 0 || *skus <= 0 || *workers <= 0 {
		return fmt.Errorf("rps, skus and workers must be positive")
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	g := load.New(load.Config{Gateway: *gateway, RPS: *rps, Duration: *duration, SKUs: *skus, Workers: *workers, Report: *report}, os.Stdout)
	return g.Run(ctx)
}

func envOr(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}
