-- Phase 1 runs lifecycle projection table (LLD Section 6).
-- LangGraph checkpoint tables are managed separately by langgraph-checkpoint-postgres.

CREATE TABLE IF NOT EXISTS runs (
    run_id text PRIMARY KEY,
    request jsonb NOT NULL,
    request_hash text NOT NULL,
    profile_hash text NOT NULL,
    workflow_version text NOT NULL,
    status text NOT NULL CHECK (
        status IN ('RUNNING', 'INTERRUPTED', 'COMPLETED', 'FAILED', 'CANCELLED')
    ),
    outcome text,
    base_commit text,
    result_ref text,
    usage jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_runs_status_updated_at ON runs (status, updated_at DESC);
