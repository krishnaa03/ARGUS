# Interview questions and honest answers

Five questions an interviewer will ask about ARGUS, with specific answers and how every number was
measured. Numbers quoted here are copied from the files named in `bench/results/`; nothing is typed by
hand.

## 1. "Walk me through what happens between a fault and its resolution."

A fault is injected by `chaosctl` (an admin knob, a Toxiproxy toxic, or a SIGKILL). The observer polls
Prometheus, Loki, `/healthz`, Docker and one synthetic order every 5 s and publishes an anomaly only
after two consecutive breaching samples (absolute threshold or one-sided z-score > 3 over a 5-minute
window with at least 24 samples). The orchestrator correlates it into an incident (one open incident
per service; anomalies on a direct dependency or caller within 30 s join it), assigns severity and moves
it `detected → triaged → diagnosing`. The diagnoser gathers evidence, asks the learner for the three
most similar past incidents, and either takes the memory fast path or runs a three-hypothesis debate
scored by a deterministic rubric. The orchestrator moves to `proposed`; the safety agent computes blast
radius and limits and approves, denies, or asks a human. On approval the remediator runs the runbook
(`restart_container`, `clear_fault`, `reset_proxy`), then verifies with three healthy probes 5 s apart
and the error rate back under threshold. The orchestrator closes `resolved`; the learner writes a
postmortem, embeds it, and updates runbook statistics. Every step is a JetStream message and an
`incident_events` row, so the dashboard timeline is the audit log.

## 2. "How did you measure MTTD, MTTR and the false-positive rate, and what do they really mean?"

`bench/campaign.py` runs faults through `chaosctl`, which writes one JSON line per fault with
`injected_at` and `cleared_at` (ground truth). The dashboard API exposes `detected_at` (incident row
insert) and `verified_at` (the `verified` execution). MTTD = `detected_at − injected_at` for the
incident on the fault's target service that opened inside `[injected_at, cleared_at + 60 s]`.
MTTR = `verified_at − injected_at`, resolved incidents only. A false positive is an incident whose
`detected_at` falls inside no fault window on any service; a symptom incident on a caller during a
fault window is correlated, not counted as an FP. Quiet windows with steady load are interleaved so
the FP denominator contains real noise. The campaign records the safety limits it ran with
(`SAFETY_MAX_ACTIONS_PER_HOUR=10000`, `SAFETY_COOLDOWN_SEC=0`, otherwise the third fault on a target
within an hour would wait for a human) and the LLM mode. The honest caveats: detection latency is
bounded below by the 5 s probe interval and the two-breach rule, memory-leak detection needs six rising
RSS samples (30 s) by design, so per-class numbers differ a lot and the per-class table in the result
file matters more than the overall mean; MTTR includes the 10–15 s verification wait.

## 3. "What is the 'LLM debate engine' and why is the verdict not made by the LLM?"

Three hypotheses: primary (temperature 0.2), advocate (0.9, must argue a different cause or service)
and devil's advocate (argue false positive or a downstream symptom). Each is a JSON object validated
with Pydantic, with one retry and a per-role fallback to the heuristic rule table, so the pipeline never
depends on a key. The verdict is `rubric.py`: 40 points for evidence coverage (validated against the
anomaly signals actually observed, not the model's claim), 30 for temporal order (the cause's first
anomaly precedes every affected service's), 30 for graph plausibility (cause is the affected service or
an upstream dependency; 15 for a sibling). Confidence is the score plus 0.10 when the primary and the
winner agree. The rubric makes diagnoses reproducible from stored evidence and lets the heuristic mode
be a real baseline. In heuristic mode the same three structures come from a rule table, so the
"debate" there is a rubric over rules, and the README says which mode produced each number.

## 4. "Where does the '38% faster diagnosis with memory' number come from?"

From `bench/memory_ablation.py`: the same faults run once with `ARGUS_MEMORY_ENABLED=false`, then again
with memory enabled after the first run's postmortems are in ChromaDB. Diagnosis time is the time the
incident spends in `diagnosing`. The mechanism is the fast path: when the best memory hit has cosine
similarity ≥ 0.90, is on the same service, was resolved, and its runbook's successes exceed failures,
the diagnoser adopts that cause at confidence 0.85 and skips the advocate, the devil's advocate and
the LLM entirely. So the number measures how often recurring incidents skip the debate, not that
retrieval makes the model smarter. In LLM mode the skip is large because each LLM call costs seconds;
in heuristic mode the absolute times are small and the percentage is noisier. The ablation file
records the mode, the per-class times and the number of fast-path hits.

## 5. "What would break this in production, and what did you deliberately not build?"

- Blast radius is computed over a six-node dependency graph (ADR-0006); the thresholds are tuned to
  that size and would need re-banding on a real topology.
- Faults are in-process knobs and proxies (ADR-0004); `clear_fault` stands in for a rollback or
  restart. The one real fault is the container kill, and its runbook is a real Docker restart.
- The observer keeps baselines in memory; a restart means a two-minute warm-up before z-scores fire
  (absolute thresholds work immediately).
- There is no joint ownership of state: the orchestrator is a single logical writer (ADR-0002); it
  recovers deadlines from Postgres but does not run as a replica set.
- Memory can confidently repeat a wrong fix on a recurring symptom with a new cause until the first
  failed verification flips the runbook statistics (ADR-0005). The per-target action limit and
  cooldown bound that damage.
- Secrets come only from environment variables; the whole system runs with no LLM key.
