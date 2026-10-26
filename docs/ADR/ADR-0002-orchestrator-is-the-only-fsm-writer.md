# ADR-0002: The orchestrator is the only writer of incident state

Status: accepted · Date: 2026-10-27

## Context

Several agents learn things that imply a state change: the diagnoser produces a diagnosis, the safety
agent a decision, the remediator an execution result. If each of them wrote `incidents.state`, two
agents could race (a late diagnosis after a timeout, a human approval after a deny) and the seven-state
machine would be enforced in six places.

## Decision

Other agents publish facts (`argus.incident.diagnosis`, `.decision`, `.execution`). Only the
orchestrator applies the transition table in `agents/argus/shared/fsm.py`, under a
`SELECT ... FOR UPDATE` on the incident row, and rejects illegal transitions with a logged error.
Every applied transition writes an `incident_events` row and publishes `argus.incident.transition`;
timeouts are deadlines stored on the row (`deadline_at`) and enforced by the orchestrator's tick loop,
so an orchestrator restart recovers them from Postgres.

## Consequences

- A fact that arrives in the wrong state (an execution result for a closed incident) is acked and
  ignored, never retried into a storm.
- The FSM has exactly one implementation and one exhaustive test suite.
- The orchestrator is a single logical writer; it scales vertically, which is fine at this incident rate.
