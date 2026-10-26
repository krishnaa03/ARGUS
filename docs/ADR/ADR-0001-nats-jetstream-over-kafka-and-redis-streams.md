# ADR-0001: NATS JetStream as the agent message bus

Status: accepted · Date: 2026-10-27

## Context

Six agents exchange anomalies, incident events, proposals, decisions and executions. The bus must give
durable, at-least-once delivery with per-agent cursors, a dead-letter path, request/reply for memory
lookups, and run as one small container in Docker Compose on a laptop.

## Options

| Option | Durability | Per-consumer cursors | Request/reply | Footprint |
| --- | --- | --- | --- | --- |
| Kafka (KRaft) | yes | yes | no (needs a second topic + correlation) | ~1 GB RAM, slow start |
| Redis Streams | yes (AOF) | consumer groups | no | small, but no subject wildcards or ack_wait/max_deliver |
| NATS JetStream | yes (file store) | durable pull consumers | built in (core NATS) | ~20 MB, starts in under a second |

## Decision

NATS JetStream. Four streams (`ANOMALIES`, `INCIDENTS`, `AGENTS`, `DLQ`) with 7-day limits retention,
one durable pull consumer per agent and subject, `max_deliver 5`, `ack_wait 30s`, and a message
`Nats-Msg-Id` header for server-side duplicate suppression. Memory lookups use core NATS request/reply
on `argus.memory.query` with a 2 s timeout, because a miss must be cheap and non-durable.

## Consequences

- Idempotency is still the handler's job: every handler inserts `msg_id` into `processed_messages`
  inside the same Postgres transaction as its effect, so redeliveries are acked and skipped.
- After five failed deliveries a message is republished to `argus.dlq.<agent>` and acked.
- Subject wildcards (`argus.anomaly.>`) let the orchestrator consume all services with one consumer.
