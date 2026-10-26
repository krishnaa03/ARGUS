CREATE TABLE IF NOT EXISTS incidents (
    id UUID PRIMARY KEY,
    service TEXT NOT NULL,
    root_service TEXT NOT NULL,
    state TEXT NOT NULL,
    severity TEXT,
    outcome TEXT,
    opened_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    closed_at TIMESTAMPTZ,
    deadline_at TIMESTAMPTZ,
    cause_class TEXT,
    cause_service TEXT,
    runbook_id TEXT,
    confidence DOUBLE PRECISION,
    needs_human BOOLEAN NOT NULL DEFAULT FALSE,
    fast_path BOOLEAN NOT NULL DEFAULT FALSE,
    diagnosis_mode TEXT,
    detected_at TIMESTAMPTZ,
    verified_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS incidents_open_idx ON incidents (service) WHERE state <> 'closed';
CREATE INDEX IF NOT EXISTS incidents_deadline_idx ON incidents (deadline_at) WHERE state <> 'closed';
CREATE INDEX IF NOT EXISTS incidents_opened_idx ON incidents (opened_at DESC);

CREATE TABLE IF NOT EXISTS incident_events (
    id BIGSERIAL PRIMARY KEY,
    incident_id UUID NOT NULL REFERENCES incidents (id) ON DELETE CASCADE,
    from_state TEXT,
    to_state TEXT NOT NULL,
    by_agent TEXT NOT NULL,
    at TIMESTAMPTZ NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS incident_events_incident_idx ON incident_events (incident_id, id);

CREATE TABLE IF NOT EXISTS anomalies (
    id UUID PRIMARY KEY,
    incident_id UUID REFERENCES incidents (id) ON DELETE SET NULL,
    service TEXT NOT NULL,
    signal TEXT NOT NULL,
    dependency TEXT,
    value DOUBLE PRECISION NOT NULL,
    baseline DOUBLE PRECISION NOT NULL,
    zscore DOUBLE PRECISION NOT NULL,
    monotonic BOOLEAN NOT NULL DEFAULT FALSE,
    first_breach_at TIMESTAMPTZ NOT NULL,
    detected_at TIMESTAMPTZ NOT NULL,
    detail JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS anomalies_service_idx ON anomalies (service, detected_at DESC);
CREATE INDEX IF NOT EXISTS anomalies_incident_idx ON anomalies (incident_id);

CREATE TABLE IF NOT EXISTS diagnoses (
    id UUID PRIMARY KEY,
    incident_id UUID NOT NULL REFERENCES incidents (id) ON DELETE CASCADE,
    mode TEXT NOT NULL,
    hypotheses JSONB NOT NULL,
    scores JSONB NOT NULL,
    winner INTEGER NOT NULL,
    confidence DOUBLE PRECISION NOT NULL,
    false_positive BOOLEAN NOT NULL DEFAULT FALSE,
    cause_class TEXT NOT NULL,
    cause_service TEXT NOT NULL,
    runbook_id TEXT NOT NULL,
    duration_ms INTEGER NOT NULL,
    memory_hits JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS diagnoses_incident_idx ON diagnoses (incident_id);

CREATE TABLE IF NOT EXISTS proposals (
    id UUID PRIMARY KEY,
    incident_id UUID NOT NULL REFERENCES incidents (id) ON DELETE CASCADE,
    diagnosis_id UUID,
    target TEXT NOT NULL,
    cause_class TEXT NOT NULL,
    runbook_id TEXT NOT NULL,
    confidence DOUBLE PRECISION NOT NULL,
    blast_radius DOUBLE PRECISION,
    impacted JSONB NOT NULL DEFAULT '[]'::jsonb,
    decision TEXT,
    reason TEXT,
    decided_by TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    decided_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS proposals_incident_idx ON proposals (incident_id);
CREATE INDEX IF NOT EXISTS proposals_pending_idx ON proposals (created_at) WHERE decision = 'needs_human';

CREATE TABLE IF NOT EXISTS executions (
    id UUID PRIMARY KEY,
    incident_id UUID NOT NULL REFERENCES incidents (id) ON DELETE CASCADE,
    runbook_id TEXT NOT NULL,
    target TEXT NOT NULL,
    status TEXT NOT NULL,
    detail JSONB NOT NULL DEFAULT '{}'::jsonb,
    started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS executions_incident_idx ON executions (incident_id);
CREATE INDEX IF NOT EXISTS executions_target_idx ON executions (target, started_at DESC);

CREATE TABLE IF NOT EXISTS processed_messages (
    msg_id UUID NOT NULL,
    agent TEXT NOT NULL,
    at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (msg_id, agent)
);

CREATE TABLE IF NOT EXISTS runbook_stats (
    runbook_id TEXT NOT NULL,
    service TEXT NOT NULL,
    successes INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (runbook_id, service)
);

CREATE TABLE IF NOT EXISTS agent_heartbeats (
    agent TEXT PRIMARY KEY,
    healthy BOOLEAN NOT NULL,
    last_seen TIMESTAMPTZ NOT NULL
);
