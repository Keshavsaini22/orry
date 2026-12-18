-- Phase 2 durable job scheduling and ownership table (Phase 2 LLD Section 3).
-- Extends runs.status CHECK constraint with QUEUED while preserving existing historical rows.

DO $$
DECLARE
    constraint_name text;
BEGIN
    FOR constraint_name IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'runs'::regclass
          AND contype = 'c'
    LOOP
        EXECUTE format('ALTER TABLE runs DROP CONSTRAINT %I', constraint_name);
    END LOOP;
END $$;

ALTER TABLE runs
    ADD CONSTRAINT runs_status_check CHECK (
        status IN ('QUEUED', 'RUNNING', 'INTERRUPTED', 'COMPLETED', 'FAILED', 'CANCELLED')
    );

CREATE TABLE IF NOT EXISTS jobs (
    run_id text PRIMARY KEY REFERENCES runs(run_id),
    status text NOT NULL CHECK (
        status IN ('PENDING', 'RUNNING', 'RECOVERING', 'COMPLETED', 'FAILED', 'CANCELLED', 'BLOCKED')
    ),
    worker_id text,
    execution_generation bigint NOT NULL DEFAULT 0 CHECK (execution_generation >= 0),
    max_attempts integer NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
    available_at timestamptz NOT NULL DEFAULT now(),
    heartbeat_at timestamptz,
    lease_expires_at timestamptz,
    cancel_requested_at timestamptz,
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (
        status <> 'RUNNING'
        OR (worker_id IS NOT NULL AND lease_expires_at IS NOT NULL)
    ),
    CHECK (
        status <> 'PENDING'
        OR (
            worker_id IS NULL
            AND cancel_requested_at IS NULL
            AND execution_generation < max_attempts
        )
    )
);

CREATE INDEX IF NOT EXISTS jobs_pending_idx
    ON jobs (available_at, created_at, run_id)
    WHERE status = 'PENDING';

CREATE INDEX IF NOT EXISTS jobs_lease_idx
    ON jobs (lease_expires_at)
    WHERE status = 'RUNNING';
