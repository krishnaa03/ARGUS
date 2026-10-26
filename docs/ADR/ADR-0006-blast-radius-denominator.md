# ADR-0006: Blast radius is measured over the dependency graph, not the service list

Status: accepted · Date: 2026-10-27

## Context

The safety policy bands blast radius at 0.34 and 0.67. With four services and radius defined as
impacted ÷ |services|, the two leaf services (inventory, payments) have three transitive callers
including themselves, radius 0.75, and would always need a human. Half of all incidents would never
auto-remediate, which defeats the point of the swarm.

## Decision

Radius = |target ∪ transitive callers| ÷ |nodes of the dependency graph|, where the graph contains the
services and the datastores they depend on (postgres, redis), read from `infra/topology.yaml`. With the
shipped topology that gives gateway 0.17, orders 0.33, inventory 0.50, payments 0.50, so leaf services
sit in the middle band and auto-remediate only with confidence ≥ 0.85. Datastores are banned targets
regardless of radius.

## Consequences

- Adding an infrastructure node a service depends on lowers every radius slightly; adding a service
  that calls many others raises them. Both are the right direction.
- The README and `docs/INTERVIEW.md` state this denominator explicitly next to every number.
