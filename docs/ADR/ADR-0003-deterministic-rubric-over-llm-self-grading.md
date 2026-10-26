# ADR-0003: A deterministic rubric scores the debate, not the LLM

Status: accepted · Date: 2026-10-27

## Context

The diagnoser runs a three-hypothesis debate (primary, advocate, devil's advocate). Something must pick
the winner. Letting the model grade its own hypotheses is cheap but not reproducible, not auditable,
and vulnerable to confident nonsense.

## Decision

`rubric.py` scores every hypothesis out of 100 from the evidence alone:

| Component | Points | Rule |
| --- | --- | --- |
| Evidence coverage | 40 | 40 × explained ÷ observed signals, where "explained" is validated against the real observed set, not the model's claim |
| Temporal order | 30 | the cause service's first anomaly precedes every affected service's first anomaly |
| Graph plausibility | 30 | cause is the affected service or one of its upstream dependencies; 15 for a sibling; else 0 |

Confidence is `score / 100`, plus 0.10 when the primary hypothesis and the winner agree, capped at 1.0.
The same rubric scores heuristic and LLM hypotheses, so the two modes are directly comparable and the
heuristic mode is a real baseline, not a stub.

## Consequences

- Diagnoses are reproducible from stored evidence; the full transcript is persisted in `diagnoses`.
- A devil's-advocate "false positive" hypothesis explains no signals, so its ceiling is 60 and the
  false-positive close path through the debate is rare by design; the observer's two-consecutive-breach
  rule is the primary false-positive control.
- The rubric cannot express causes the topology does not know about; new services must be added to
  `infra/topology.yaml`.
