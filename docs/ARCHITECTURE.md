# ARGUS architecture

ARGUS is six Python agents over NATS JetStream that detect, diagnose, gate, remediate and learn from
incidents in a four-service Go stack, with a chaos tool that injects the faults the benchmark measures.

## Components

```mermaid
flowchart LR
  subgraph target["Target stack (Go)"]
    LG[loadgen] --> GW[api-gateway]
    GW -->|toxiproxy| OR[orders]
    OR -->|toxiproxy| INV[inventory]
    OR -->|toxiproxy| PAY[payments]
    OR -->|toxiproxy| PG[(postgres: shop)]
    PAY -->|toxiproxy| PG
    INV -->|toxiproxy| RD[(redis)]
  end
  subgraph obs["Observability"]
    PROM[Prometheus]
    LOKI[Loki + Promtail]
    GRAF[Grafana]
  end
  subgraph swarm["ARGUS agents (Python)"]
    OBS[observer] --> NATS{{NATS JetStream}}
    NATS --> ORC[orchestrator]
    ORC --> NATS
    NATS --> DIA[diagnoser]
    DIA --> NATS
    NATS --> SAF[safety]
    SAF --> NATS
    NATS --> REM[remediator]
    REM --> NATS
    NATS --> LRN[learner]
    LRN --> CH[(ChromaDB)]
    DIA -.memory query.-> LRN
    DASH[dashboard API + React page] --> NATS
  end
  ARGPG[(postgres: argus)]
  target --> PROM
  target --> LOKI
  OBS --> PROM
  OBS --> LOKI
  OBS -->|synthetic order| GW
  DIA --> PROM
  DIA --> LOKI
  REM -->|admin API / docker / toxiproxy| target
  ORC --> ARGPG
  DIA --> ARGPG
  SAF --> ARGPG
  REM --> ARGPG
  LRN --> ARGPG
  DASH --> ARGPG
  CHAOS[chaosctl] -->|faults| target
  CTL[argusctl] --> DASH
  CTL -->|decision| NATS
```

| Component | Runtime | Reads | Writes |
| --- | --- | --- | --- |
| observer | Python, one process, four probes every 5 s | Prometheus, Loki, `/healthz`, Docker, gateway | `argus.anomaly.<service>` |
| orchestrator | Python, the only FSM writer | anomalies, diagnoses, decisions, executions | `incidents`, `incident_events`, `argus.incident.*` |
| diagnoser | Python, heuristic or LLM debate | transitions to `diagnosing`, Prometheus, Loki, memory | `diagnoses`, `argus.incident.diagnosis` |
| safety | Python, pure policy | proposals, execution history | `proposals.decision`, `argus.incident.decision` |
| remediator | Python, runbooks | transitions to `remediating` / `verifying` | Docker, admin API, Toxiproxy, `executions`, `argus.incident.execution` |
| learner | Python, memory | `argus.incident.closed` | postmortems, ChromaDB, `runbook_stats`, answers `argus.memory.query` |
| dashboard | FastAPI + WebSocket + React page | everything above | human decisions |

## Data flow for one incident

```mermaid
sequenceDiagram
  autonumber
  participant C as chaosctl
  participant T as target service
  participant O as observer
  participant N as NATS JetStream
  participant R as orchestrator
  participant D as diagnoser
  participant S as safety
  participant M as remediator
  participant L as learner
  C->>T: inject fault (admin knob / toxic / SIGKILL)
  loop every 5 s
    O->>T: metrics, health, logs, synthetic order
  end
  O->>N: argus.anomaly.<svc> (after 2 consecutive breaches)
  N->>R: anomaly
  R->>R: correlate → open incident (detected) → triaged → diagnosing
  R->>N: argus.incident.transition
  N->>D: transition(to=diagnosing)
  D->>L: argus.memory.query (request/reply, 2 s)
  L-->>D: top-3 similar incidents
  alt memory hit ≥ 0.90 on same service with a working runbook
    D->>D: fast path: adopt cause, confidence 0.85
  else
    D->>D: evidence → H1/H2/H3 → rubric → verdict
  end
  D->>N: argus.incident.diagnosis
  N->>R: diagnosis → proposed
  R->>N: argus.incident.proposal
  N->>S: proposal
  S->>S: blast radius, limits, policy
  S->>N: argus.incident.decision (approve / deny / needs_human)
  N->>R: decision → remediating
  R->>N: transition
  N->>M: transition(to=remediating)
  M->>T: runbook action (restart / clear fault / reset proxy)
  M->>N: execution(done)
  N->>R: execution → verifying
  R->>N: transition
  N->>M: transition(to=verifying)
  M->>T: 3 healthy probes 5 s apart + error rate under threshold
  M->>N: execution(verified | failed)
  N->>R: execution → closed(resolved | rolled_back)
  R->>N: argus.incident.closed
  N->>L: closed
  L->>L: postmortem.md, embed summary, runbook_stats
```

## Incident state machine

```mermaid
stateDiagram-v2
  [*] --> detected: first anomaly correlated into a new incident
  detected --> triaged: evidence request sent, severity assigned
  detected --> closed: 10 s timeout (escalated)
  triaged --> diagnosing: evidence window fixed
  triaged --> closed: 10 s timeout (escalated)
  diagnosing --> proposed: diagnosis + runbook
  diagnosing --> closed: false_positive, or 30 s timeout (escalated)
  proposed --> remediating: safety or human approves
  proposed --> closed: deny, 20 s automated timeout, or 10 min human timeout (escalated)
  remediating --> verifying: action returned
  remediating --> closed: action failed (rolled_back), or 30 s timeout (escalated)
  verifying --> closed: resolved on 3 healthy probes 5 s apart; rolled_back on failure; 25 s timeout
  closed --> [*]
```

Exactly seven states. The transition table, the per-state timeouts and the outcomes allowed from each
state live in `agents/argus/shared/fsm.py`. The orchestrator applies them under a row lock and
rejects anything else.

## Invariants

1. Only the orchestrator writes `incidents.state`. Other agents publish facts.
2. Every bus handler claims `msg_id` in `processed_messages` inside the same transaction as its effect,
   so redelivery is idempotent. After five failed deliveries a message goes to `argus.dlq.<agent>`.
3. A service has at most one open incident. Anomalies on a service with an open incident, or on a
   direct dependency or caller of a service whose incident opened within 30 s, join that incident.
4. An anomaly is published only after two consecutive breaching samples; samples taken during a breach
   streak never enter the baseline window.
5. Every transition has a deadline stored on the incident row; the orchestrator tick closes expired
   incidents with the outcome in the FSM's timeout table, and recovery after a restart is the same loop.
6. The diagnosis verdict is a pure function of stored evidence (`rubric.py`); the transcript is persisted.
7. Blast radius = |target ∪ transitive callers| ÷ |dependency-graph nodes| (ADR-0006); banned nodes
   always need a human; actions per hour and cooldown are enforced per target from `executions`.
8. Verification requires three consecutive healthy probes 5 s apart and the error rate back under
   the runbook threshold; otherwise the incident closes `rolled_back` and counts as escalated.
9. Every number in the README comes from `bench/` and a file in `bench/results/`.

## Message bus

| Stream | Subjects | Producers → consumers |
| --- | --- | --- |
| ANOMALIES | `argus.anomaly.<service>` | observer → orchestrator |
| INCIDENTS | `argus.incident.{opened,transition,evidence,diagnosis,proposal,decision,execution,closed}` | orchestrator ↔ diagnoser, safety, remediator, learner, dashboard, argusctl |
| AGENTS | `argus.agent.heartbeat` | every agent → dashboard |
| DLQ | `argus.dlq.<agent>` | the bus wrapper on repeated handler failure |
| core NATS | `argus.memory.query` | diagnoser → learner (request/reply) |

All payloads are Pydantic models in `agents/argus/shared/models.py` with `msg_id`, `schema_version`,
`at` and `source_agent`.

## Storage

Postgres database `argus` (migrations in `agents/argus/shared/migrations/`, applied by every agent at
startup under an advisory lock): `incidents`, `incident_events`, `anomalies`, `diagnoses`, `proposals`,
`executions`, `processed_messages`, `runbook_stats`, `agent_heartbeats`. Postgres database `shop` is
the target stack's own. ChromaDB (`incidents` collection, cosine space, 384-d `all-MiniLM-L6-v2`
embeddings from fastembed) holds one document per closed incident.

## Target stack and fault surface

Four Go services behind the gateway; every downstream call goes through a named Toxiproxy proxy so
latency and partitions are injectable without privileges. Each service exposes `/healthz`, `/readyz`,
`/metrics` and an admin port with `POST /admin/fault` for in-process, deterministic, reversible faults.
`infra/topology.yaml` declares the dependency DAG, the proxies and the banned infrastructure nodes;
chaosctl, the observer, the diagnoser, the safety agent and the remediator all read it.

| Fault class | Mechanism | Primary signals | Runbook |
| --- | --- | --- | --- |
| container_kill | SIGKILL via Docker API | health, container_down, synthetic | restart_container |
| cpu_spike | admin knob: busy goroutines | cpu_rate, latency_p95 | clear_fault |
| memory_leak | admin knob: retained allocations | rss (monotonic rise) | clear_fault |
| error_burst | admin knob: 5xx fraction | error_rate, log_errors, synthetic | clear_fault |
| latency_injection | Toxiproxy latency toxic on the target's downstream proxy | latency_p95, dependency_latency | reset_proxy |
| dependency_outage | Toxiproxy timeout toxic on the target's datastore proxy | dependency_errors, error_rate | reset_proxy |

## Operating modes

| Mode | LLM | Diagnosis | When |
| --- | --- | --- | --- |
| heuristic | none | rule table + rubric | default; CI, no key set |
| llm | Gemini (default) or OpenAI | three-hypothesis debate + rubric, heuristic fallback per role | `GEMINI_API_KEY` or `OPENAI_API_KEY` set |
| fast_path | none | memory hit adopted | either mode, when memory is enabled and a close match exists |

The README states which mode produced each number.
