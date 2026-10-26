package chaos

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"time"

	"github.com/google/uuid"

	"github.com/KrishnaSaraf03/ARGUS/cmd/internal/adminapi"
	"github.com/KrishnaSaraf03/ARGUS/cmd/internal/dockerapi"
	"github.com/KrishnaSaraf03/ARGUS/cmd/internal/jsonl"
	"github.com/KrishnaSaraf03/ARGUS/cmd/internal/topology"
	"github.com/KrishnaSaraf03/ARGUS/cmd/internal/toxiproxy"
)

const (
	ClassContainerKill     = "container_kill"
	ClassCPUSpike          = "cpu_spike"
	ClassMemoryLeak        = "memory_leak"
	ClassErrorBurst        = "error_burst"
	ClassLatencyInjection  = "latency_injection"
	ClassDependencyOutage  = "dependency_outage"
	ToxicLatency           = "argus_latency"
	ToxicTimeout           = "argus_timeout"
	ClearedByChaosctl      = "chaosctl"
	ClearedByExternal      = "external"
	defaultLatencyMs       = 800
	defaultLatencyJitterMs = 100
)

var Classes = []string{ClassContainerKill, ClassCPUSpike, ClassMemoryLeak, ClassErrorBurst, ClassLatencyInjection, ClassDependencyOutage}

var adminParams = map[string]map[string]any{
	ClassCPUSpike:   {"workers": 4},
	ClassMemoryLeak: {"mb_per_sec": 8},
	ClassErrorBurst: {"fraction": 0.5},
}

type Record struct {
	FaultID    *string        `json:"fault_id"`
	RunID      string         `json:"run_id,omitempty"`
	Class      string         `json:"class"`
	Target     string         `json:"target"`
	InjectedAt *time.Time     `json:"injected_at,omitempty"`
	ClearedAt  *time.Time     `json:"cleared_at"`
	ClearedBy  *string        `json:"cleared_by"`
	Params     map[string]any `json:"params,omitempty"`
	Event      string         `json:"event,omitempty"`
}

type Injector struct {
	Topology   *topology.Topology
	Containers dockerapi.Containers
	Toxiproxy  *toxiproxy.Client
	AdminToken string
	Admin      func(baseURL, token string) *adminapi.Client
	Out        *jsonl.Writer
	RunID      string
	Log        *slog.Logger
	Now        func() time.Time
	Sleep      func(ctx context.Context, d time.Duration) error
}

func (i *Injector) defaults() {
	if i.Admin == nil {
		i.Admin = adminapi.New
	}
	if i.Now == nil {
		i.Now = time.Now
	}
	if i.Sleep == nil {
		i.Sleep = func(ctx context.Context, d time.Duration) error {
			t := time.NewTimer(d)
			defer t.Stop()
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-t.C:
				return nil
			}
		}
	}
	if i.Log == nil {
		i.Log = slog.Default()
	}
}

func ValidClass(class string) bool {
	for _, c := range Classes {
		if c == class {
			return true
		}
	}
	return false
}

func (i *Injector) proxyFor(class, target string) (string, error) {
	switch class {
	case ClassLatencyInjection:
		return i.Topology.DefaultDownstreamProxy(target)
	case ClassDependencyOutage:
		return i.Topology.OutageProxy(target)
	default:
		return "", fmt.Errorf("class %s has no proxy", class)
	}
}

func (i *Injector) apply(ctx context.Context, class, target string) (map[string]any, error) {
	svc, err := i.Topology.Service(target)
	if err != nil {
		return nil, err
	}
	switch class {
	case ClassContainerKill:
		if err := i.Containers.Kill(ctx, svc.Container); err != nil {
			return nil, err
		}
		return map[string]any{"container": svc.Container, "signal": "SIGKILL"}, nil
	case ClassCPUSpike, ClassMemoryLeak, ClassErrorBurst:
		st, err := i.Admin(svc.AdminURL, i.AdminToken).Inject(ctx, class, adminParams[class])
		if err != nil {
			return nil, err
		}
		return st.Params, nil
	case ClassLatencyInjection:
		proxy, err := i.proxyFor(class, target)
		if err != nil {
			return nil, err
		}
		if err := i.Toxiproxy.AddToxic(ctx, proxy, toxiproxy.LatencyToxic(ToxicLatency, defaultLatencyMs, defaultLatencyJitterMs)); err != nil {
			return nil, err
		}
		return map[string]any{"proxy": proxy, "latency_ms": defaultLatencyMs, "jitter_ms": defaultLatencyJitterMs}, nil
	case ClassDependencyOutage:
		proxy, err := i.proxyFor(class, target)
		if err != nil {
			return nil, err
		}
		if err := i.Toxiproxy.AddToxic(ctx, proxy, toxiproxy.TimeoutToxic(ToxicTimeout)); err != nil {
			return nil, err
		}
		return map[string]any{"proxy": proxy, "timeout": 0}, nil
	default:
		return nil, fmt.Errorf("unknown fault class %q (known: %v)", class, Classes)
	}
}

func (i *Injector) IsActive(ctx context.Context, class, target string) (bool, error) {
	svc, err := i.Topology.Service(target)
	if err != nil {
		return false, err
	}
	switch class {
	case ClassContainerKill:
		running, err := i.Containers.Running(ctx, svc.Container)
		if err != nil {
			return false, err
		}
		return !running, nil
	case ClassCPUSpike, ClassMemoryLeak, ClassErrorBurst:
		st, err := i.Admin(svc.AdminURL, i.AdminToken).Status(ctx)
		if err != nil {
			return false, err
		}
		return st.Active() && *st.Kind == class, nil
	case ClassLatencyInjection, ClassDependencyOutage:
		proxy, err := i.proxyFor(class, target)
		if err != nil {
			return false, err
		}
		p, err := i.Toxiproxy.Proxy(ctx, proxy)
		if err != nil {
			return false, err
		}
		for _, t := range p.Toxics {
			if t.Name == ToxicLatency || t.Name == ToxicTimeout {
				return true, nil
			}
		}
		return false, nil
	default:
		return false, fmt.Errorf("unknown fault class %q", class)
	}
}

func (i *Injector) ClearClass(ctx context.Context, class, target string) error {
	svc, err := i.Topology.Service(target)
	if err != nil {
		return err
	}
	switch class {
	case ClassContainerKill:
		running, err := i.Containers.Running(ctx, svc.Container)
		if err != nil {
			return err
		}
		if running {
			return nil
		}
		return i.Containers.Start(ctx, svc.Container)
	case ClassCPUSpike, ClassMemoryLeak, ClassErrorBurst:
		_, err := i.Admin(svc.AdminURL, i.AdminToken).Clear(ctx)
		return err
	case ClassLatencyInjection, ClassDependencyOutage:
		proxy, err := i.proxyFor(class, target)
		if err != nil {
			return err
		}
		_, err = i.Toxiproxy.RemoveAllToxics(ctx, proxy)
		return err
	default:
		return fmt.Errorf("unknown fault class %q", class)
	}
}

func (i *Injector) ClearAll(ctx context.Context, target string) error {
	var errs []error
	for _, class := range []string{ClassContainerKill, ClassCPUSpike, ClassLatencyInjection, ClassDependencyOutage} {
		if err := i.ClearClass(ctx, class, target); err != nil {
			errs = append(errs, err)
		}
	}
	return errors.Join(errs...)
}

type InjectOptions struct {
	Class    string
	Target   string
	Duration time.Duration
	NoWait   bool
}

func (i *Injector) Inject(ctx context.Context, opts InjectOptions) (Record, error) {
	i.defaults()
	if !ValidClass(opts.Class) {
		return Record{}, fmt.Errorf("unknown fault class %q (known: %v)", opts.Class, Classes)
	}
	params, err := i.apply(ctx, opts.Class, opts.Target)
	if err != nil {
		return Record{}, fmt.Errorf("inject %s on %s: %w", opts.Class, opts.Target, err)
	}
	id := uuid.NewString()
	injectedAt := i.Now().UTC()
	rec := Record{FaultID: &id, RunID: i.RunID, Class: opts.Class, Target: opts.Target, InjectedAt: &injectedAt, Params: params}
	i.Log.Warn("fault_injected", "fault_id", id, "class", opts.Class, "target", opts.Target, "params", params)
	if opts.NoWait {
		return rec, i.Out.Append(rec)
	}
	waitErr := i.Sleep(ctx, opts.Duration)
	clearCtx := context.WithoutCancel(ctx)
	active, err := i.IsActive(clearCtx, opts.Class, opts.Target)
	if err != nil {
		i.Log.Warn("fault_status_unknown", "error", err)
		active = true
	}
	by := ClearedByExternal
	if active {
		if err := i.ClearClass(clearCtx, opts.Class, opts.Target); err != nil {
			return rec, errors.Join(fmt.Errorf("clear %s on %s: %w", opts.Class, opts.Target, err), i.Out.Append(rec))
		}
		by = ClearedByChaosctl
	}
	clearedAt := i.Now().UTC()
	rec.ClearedAt = &clearedAt
	rec.ClearedBy = &by
	i.Log.Info("fault_cleared", "fault_id", id, "cleared_by", by)
	if err := i.Out.Append(rec); err != nil {
		return rec, err
	}
	if waitErr != nil && !errors.Is(waitErr, context.Canceled) {
		return rec, waitErr
	}
	return rec, nil
}

func (i *Injector) Clear(ctx context.Context, class, target string) (Record, error) {
	i.defaults()
	var err error
	switch {
	case class == "":
		err = i.ClearAll(ctx, target)
	case !ValidClass(class):
		return Record{}, fmt.Errorf("unknown fault class %q (known: %v)", class, Classes)
	default:
		err = i.ClearClass(ctx, class, target)
	}
	if err != nil {
		return Record{}, fmt.Errorf("clear %s: %w", target, err)
	}
	clearedAt := i.Now().UTC()
	rec := Record{Class: class, Target: target, ClearedAt: &clearedAt, Event: "clear"}
	return rec, i.Out.Append(rec)
}

func (i *Injector) Status(ctx context.Context, target string) (map[string]bool, error) {
	i.defaults()
	out := map[string]bool{}
	var errs []error
	for _, class := range Classes {
		active, err := i.IsActive(ctx, class, target)
		if err != nil {
			errs = append(errs, err)
			continue
		}
		out[class] = active
	}
	return out, errors.Join(errs...)
}
