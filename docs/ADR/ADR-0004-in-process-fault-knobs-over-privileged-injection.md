# ADR-0004: Faults are injected through in-process admin knobs and Toxiproxy, not privileged tooling

Status: accepted · Date: 2026-10-27

## Context

The benchmark needs 500+ injected faults across six classes that are deterministic, reversible, cheap
to clear, and safe to run on a developer machine. `stress-ng`, `tc netem` and cgroup manipulation need
`CAP_SYS_ADMIN`/`NET_ADMIN`, behave differently across kernels and Docker Desktop, and are not cleanly
reversible.

## Decision

Each Go service exposes an admin port (bearer token) with `POST /admin/fault {kind, params}` and
`DELETE /admin/fault` for `cpu_spike`, `memory_leak`, `error_burst` and `slow_handler`. All inter-service
and datastore calls go through Toxiproxy, so `latency_injection` and `dependency_outage` are toxics on
named proxies. `container_kill` is the one real fault: SIGKILL through the Docker Engine API, and target
containers run with `restart: "no"` so ARGUS's `restart_container` runbook is a genuine remediation.

## Consequences

- Every fault has an exact `injected_at`/`cleared_at`, which is what makes MTTD/MTTR measurable.
- A memory leak is capped (`max_mb`) so the host is never OOM-killed; the RSS detector sees a monotonic
  rise, which is what matters.
- The remediator's `clear_fault` runbook is honest about what it does: it clears an injected fault
  knob, which stands in for a config rollback or a process restart in a real stack. `docs/INTERVIEW.md`
  says this plainly.
