package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/KrishnaSaraf03/ARGUS/cmd/internal/chaos"
	"github.com/KrishnaSaraf03/ARGUS/cmd/internal/dockerapi"
	"github.com/KrishnaSaraf03/ARGUS/cmd/internal/jsonl"
	"github.com/KrishnaSaraf03/ARGUS/cmd/internal/topology"
	"github.com/KrishnaSaraf03/ARGUS/cmd/internal/toxiproxy"
)

const usage = `chaosctl inject <class> --target <svc> [--duration 45s] [--topology path] [--out file.jsonl] [--run id] [--no-wait]
chaosctl clear --target <svc> [--class <class>] [--topology path] [--out file.jsonl]
chaosctl status --target <svc> [--topology path]

classes: container_kill cpu_spike memory_leak error_burst latency_injection dependency_outage`

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, "chaosctl:", err)
		os.Exit(1)
	}
}

type common struct {
	target   string
	topology string
	out      string
	run      string
}

func bind(fs *flag.FlagSet, c *common) {
	fs.StringVar(&c.target, "target", "", "target service name")
	fs.StringVar(&c.topology, "topology", envOr("TOPOLOGY_PATH", "infra/topology.local.yaml"), "topology yaml")
	fs.StringVar(&c.out, "out", "", "faults jsonl output (default bench/results/faults-<run>.jsonl)")
	fs.StringVar(&c.run, "run", envOr("CHAOS_RUN_ID", time.Now().UTC().Format("20060102T150405Z")), "run id")
}

func envOr(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}

func build(c common) (*chaos.Injector, error) {
	if c.target == "" {
		return nil, errors.New("--target is required")
	}
	topo, err := topology.Load(c.topology)
	if err != nil {
		return nil, err
	}
	containers, err := dockerapi.New()
	if err != nil {
		return nil, err
	}
	out := c.out
	if out == "" {
		out = "bench/results/faults-" + c.run + ".jsonl"
	}
	log := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	return &chaos.Injector{
		Topology:   topo,
		Containers: containers,
		Toxiproxy:  toxiproxy.New(topo.ToxiproxyURL),
		AdminToken: os.Getenv("ADMIN_TOKEN"),
		Out:        jsonl.New(out),
		RunID:      c.run,
		Log:        log,
	}, nil
}

func run(args []string) error {
	if len(args) == 0 {
		return errors.New("missing command\n" + usage)
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	switch args[0] {
	case "inject":
		return runInject(ctx, args[1:])
	case "clear":
		return runClear(ctx, args[1:])
	case "status":
		return runStatus(ctx, args[1:])
	case "help", "-h", "--help":
		_, err := fmt.Fprintln(os.Stdout, usage)
		return err
	default:
		return fmt.Errorf("unknown command %q\n%s", args[0], usage)
	}
}

func runInject(ctx context.Context, args []string) error {
	if len(args) == 0 || !chaos.ValidClass(args[0]) {
		return fmt.Errorf("inject needs a class as first argument, one of %v", chaos.Classes)
	}
	class := args[0]
	fs := flag.NewFlagSet("inject", flag.ContinueOnError)
	var c common
	bind(fs, &c)
	duration := fs.Duration("duration", 45*time.Second, "how long to keep the fault before clearing it")
	noWait := fs.Bool("no-wait", false, "return immediately without clearing")
	if err := fs.Parse(args[1:]); err != nil {
		return err
	}
	injector, err := build(c)
	if err != nil {
		return err
	}
	defer closeContainers(injector)
	rec, err := injector.Inject(ctx, chaos.InjectOptions{Class: class, Target: c.target, Duration: *duration, NoWait: *noWait})
	if err != nil {
		return err
	}
	return print(rec)
}

func runClear(ctx context.Context, args []string) error {
	fs := flag.NewFlagSet("clear", flag.ContinueOnError)
	var c common
	bind(fs, &c)
	class := fs.String("class", "", "fault class to clear (default: every class)")
	if err := fs.Parse(args); err != nil {
		return err
	}
	injector, err := build(c)
	if err != nil {
		return err
	}
	defer closeContainers(injector)
	rec, err := injector.Clear(ctx, *class, c.target)
	if err != nil {
		return err
	}
	return print(rec)
}

func runStatus(ctx context.Context, args []string) error {
	fs := flag.NewFlagSet("status", flag.ContinueOnError)
	var c common
	bind(fs, &c)
	if err := fs.Parse(args); err != nil {
		return err
	}
	injector, err := build(c)
	if err != nil {
		return err
	}
	defer closeContainers(injector)
	status, err := injector.Status(ctx, c.target)
	if printErr := print(map[string]any{"target": c.target, "active": status}); printErr != nil {
		return printErr
	}
	return err
}

func closeContainers(i *chaos.Injector) {
	if err := i.Containers.Close(); err != nil {
		slog.Warn("close docker client", "error", err)
	}
}

func print(v any) error {
	enc := json.NewEncoder(os.Stdout)
	if err := enc.Encode(v); err != nil {
		return fmt.Errorf("print: %w", err)
	}
	return nil
}
