package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"strings"
	"text/tabwriter"
	"time"

	"github.com/KrishnaSaraf03/ARGUS/cmd/internal/argusapi"
)

const usage = `argusctl incidents [--pending] [--limit 50] [--state closed]
argusctl incident <id>
argusctl approve <incident_id> [--by name]
argusctl reject <incident_id> [--reason text] [--by name]
argusctl health

env: ARGUS_API_URL (default http://localhost:8000), NATS_URL (default nats://localhost:4222)`

func main() {
	if err := run(os.Args[1:], os.Stdout, argusapi.NatsPublisher{URL: envOr("NATS_URL", "nats://localhost:4222")}); err != nil {
		fmt.Fprintln(os.Stderr, "argusctl:", err)
		os.Exit(1)
	}
}

func envOr(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}

func run(args []string, out io.Writer, pub argusapi.Publisher) error {
	if len(args) == 0 {
		return errors.New("missing command\n" + usage)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	api := argusapi.New(envOr("ARGUS_API_URL", "http://localhost:8000"))
	switch args[0] {
	case "incidents":
		return incidents(ctx, api, args[1:], out)
	case "incident":
		if len(args) < 2 {
			return errors.New("incident needs an id")
		}
		raw, err := api.Incident(ctx, args[1])
		if err != nil {
			return err
		}
		return writeJSON(out, raw)
	case "approve", "reject":
		return decide(ctx, pub, args[0], args[1:], out)
	case "health":
		raw, err := api.Health(ctx)
		if err != nil {
			return err
		}
		return writeJSON(out, raw)
	case "help", "-h", "--help":
		_, err := fmt.Fprintln(out, usage)
		return err
	default:
		return fmt.Errorf("unknown command %q\n%s", args[0], usage)
	}
}

func incidents(ctx context.Context, api *argusapi.Client, args []string, out io.Writer) error {
	fs := flag.NewFlagSet("incidents", flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	pending := fs.Bool("pending", false, "show proposals waiting for a human")
	limit := fs.Int("limit", 50, "max rows")
	state := fs.String("state", "", "filter by state")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *pending {
		rows, err := api.PendingProposals(ctx)
		if err != nil {
			return err
		}
		return printPending(out, rows)
	}
	rows, err := api.Incidents(ctx, *state, *limit)
	if err != nil {
		return err
	}
	return printIncidents(out, rows)
}

func decide(ctx context.Context, pub argusapi.Publisher, verb string, args []string, out io.Writer) error {
	if len(args) == 0 {
		return fmt.Errorf("%s needs an incident id", verb)
	}
	fs := flag.NewFlagSet(verb, flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	by := fs.String("by", envOr("USER", "operator"), "who decided")
	reason := fs.String("reason", "", "reason")
	if err := fs.Parse(args[1:]); err != nil {
		return err
	}
	decision := "approve"
	if verb == "reject" {
		decision = "deny"
	}
	if *reason == "" {
		*reason = decision + "d via argusctl"
	}
	d, err := argusapi.NewDecision(args[0], decision, *reason, *by, time.Now())
	if err != nil {
		return err
	}
	if err := argusapi.PublishDecision(ctx, pub, d); err != nil {
		return err
	}
	_, err = fmt.Fprintf(out, "published %s for incident %s (msg %s)\n", d.Decision, d.IncidentID, d.MsgID)
	return err
}

func deref(s *string) string {
	if s == nil {
		return "-"
	}
	return *s
}

type table struct {
	tw  *tabwriter.Writer
	err error
}

func newTable(out io.Writer) *table {
	return &table{tw: tabwriter.NewWriter(out, 0, 4, 2, ' ', 0)}
}

func (t *table) row(format string, args ...any) {
	if t.err != nil {
		return
	}
	_, t.err = fmt.Fprintf(t.tw, format, args...)
}

func (t *table) flush() error {
	if t.err != nil {
		return fmt.Errorf("print: %w", t.err)
	}
	if err := t.tw.Flush(); err != nil {
		return fmt.Errorf("print: %w", err)
	}
	return nil
}

func printIncidents(out io.Writer, rows []argusapi.Incident) error {
	t := newTable(out)
	t.row("ID\tSERVICE\tSTATE\tSEV\tOUTCOME\tCAUSE\tRUNBOOK\tCONF\tHUMAN\tOPENED\n")
	for _, r := range rows {
		conf := "-"
		if r.Confidence != nil {
			conf = fmt.Sprintf("%.2f", *r.Confidence)
		}
		t.row("%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%v\t%s\n",
			short(r.ID), r.Service, r.State, deref(r.Severity), deref(r.Outcome), deref(r.CauseClass), deref(r.RunbookID), conf, r.NeedsHuman, r.OpenedAt)
	}
	return t.flush()
}

func printPending(out io.Writer, rows []argusapi.Proposal) error {
	t := newTable(out)
	t.row("INCIDENT\tTARGET\tCAUSE\tRUNBOOK\tCONF\tRADIUS\tCREATED\n")
	for _, r := range rows {
		radius := "-"
		if r.BlastRadius != nil {
			radius = fmt.Sprintf("%.2f", *r.BlastRadius)
		}
		t.row("%s\t%s\t%s\t%s\t%.2f\t%s\t%s\n", r.IncidentID, r.Target, r.CauseClass, r.RunbookID, r.Confidence, radius, r.CreatedAt)
	}
	if len(rows) == 0 {
		t.row("(no proposals waiting for a human)\n")
	}
	return t.flush()
}

func short(id string) string {
	if len(id) > 8 && strings.Count(id, "-") == 4 {
		return id[:8]
	}
	return id
}

func writeJSON(out io.Writer, raw json.RawMessage) error {
	var buf bytes.Buffer
	if err := json.Indent(&buf, raw, "", "  "); err != nil {
		return fmt.Errorf("format: %w", err)
	}
	_, err := fmt.Fprintln(out, buf.String())
	return err
}
