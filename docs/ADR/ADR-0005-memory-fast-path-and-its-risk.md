# ADR-0005: Incident memory fast path

Status: accepted · Date: 2026-10-27

## Context

Most incidents in a small stack recur: the same service, the same signal pattern, the same fix. The
diagnoser's full path (evidence, three hypotheses, rubric) costs seconds in heuristic mode and tens of
seconds with an LLM. The learner already stores a postmortem summary per closed incident in ChromaDB.

## Decision

Before the debate, the diagnoser asks the learner for the top-3 similar incidents. If the best hit has
cosine similarity ≥ 0.90, is on the same service, closed `resolved`, and its runbook's success count
for that service exceeds its failures, the diagnoser adopts that cause with confidence 0.85, skips the
advocate and devil's-advocate hypotheses and the LLM entirely, and marks the diagnosis `fast_path`.
`ARGUS_MEMORY_ENABLED=false` disables retrieval, which is how the ablation benchmark measures the gain.

## Risks accepted

- A recurring symptom with a new cause is misdiagnosed until the first failed verification; the
  runbook stats then flip (failures ≥ successes) and the fast path stops firing for that pair.
- Confidence 0.85 is enough for auto-remediation in the middle blast-radius band, so the fast path can
  act on inventory/payments without a debate. The safety limits (actions per hour, cooldown) bound
  the damage of a repeated wrong fix.
- The reported "faster diagnosis with memory" number measures exactly this skip; it is not a claim
  that retrieval makes the LLM smarter.
