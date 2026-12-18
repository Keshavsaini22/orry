# Orrry — Phase 2 Low-Level Design
Version 1.0 · Implementation baseline · December 2026

## 1. Scope
Extend Phase 1 into a durable concurrent execution engine. Preserve the existing seven-stage LangGraph workflow, agents, deterministic verification and honest fallback. One bug equals one run; each execution attempt owns an isolated sandbox. Support simultaneous investigations of the same repository.

Deliver PostgreSQL scheduling, supervised processes, leases, recovery, cancellation, approved Docker Compose execution, CLI and integration tests. Phase 3 adds Playwright; Phase 4 adds Asana, Express/TypeScript/Prisma, RabbitMQ transport and GitLab MR publication. No Redis, Celery, distributed workers, custom checkpointer, generic Compose transformation engine or additional agents. Never auto-merge or deploy.

This design uses the supplied handoff, source tree and target configuration, not an independent source audit. Validate existing types and APIs before changes.

## 2. Architecture
```text
CLI / future RabbitMQ consumer
           |
       JobService
           |
 PostgreSQL runs + jobs + checkpoints
           |
     WorkerSupervisor
       /          \
 spawned worker  spawned worker
       |          |
 RunOrchestrator (existing)
       |          |
 LangGraph workflow (existing)
       |          |
 isolated sandbox A / sandbox B
```
Single approved Linux host, one supervisor, two configurable slots. Use synchronous psycopg and multiprocessing spawn. Each attempt owns its connections, model context, budget and workspace. Supervisor handles infrastructure, not AI decisions. CLI and future consumer call the same JobService.

## 3. Persistence and state machines
Keep runs as investigation/result projection; jobs represents scheduling and ownership; LangGraph checkpoints represent workflow progress. One job per scheduled run; historical Phase 1 records may lack jobs. A completed job does not imply a verified fix.

Add migration `002_jobs.sql` (next unused number if necessary); never edit applied migrations. Use existing checksum mechanism. Proposed SQL; match run_id type to existing runs PK:
```sql
CREATE TABLE jobs (
 run_id UUID PRIMARY KEY REFERENCES runs(run_id),
 status TEXT NOT NULL CHECK (status IN
 ('PENDING','RUNNING','RECOVERING','COMPLETED','FAILED','CANCELLED','BLOCKED')),
 worker_id TEXT,
 execution_generation BIGINT NOT NULL DEFAULT 0 CHECK (execution_generation >= 0),
 max_attempts INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
 available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 heartbeat_at TIMESTAMPTZ,
 lease_expires_at TIMESTAMPTZ,
 cancel_requested_at TIMESTAMPTZ,
 last_error TEXT,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 CHECK (status <> 'RUNNING' OR
 (worker_id IS NOT NULL AND lease_expires_at IS NOT NULL)),
 CHECK (status <> 'PENDING' OR worker_id IS NULL)
);
CREATE INDEX jobs_pending_idx ON jobs(available_at,created_at,run_id)
 WHERE status='PENDING';
CREATE INDEX jobs_lease_idx ON jobs(lease_expires_at) WHERE status='RUNNING';
```
Generation doubles as attempt count; increment only on claim, never reset. No separate attempt history initially. Retain previous owner/generation during recovery or blocked cleanup. Bound and redact errors.

| Job state | Run projection | Allowed next states |
|---|---|---|
| PENDING | QUEUED | RUNNING, CANCELLED |
| RUNNING | RUNNING | RECOVERING, COMPLETED, FAILED, BLOCKED |
| RECOVERING | INTERRUPTED | PENDING, COMPLETED, CANCELLED, FAILED, BLOCKED |
| COMPLETED | Existing completed status + actual outcome | None |
| FAILED | FAILED | None automatically |
| CANCELLED | CANCELLED | None |
| BLOCKED | BLOCKED or terminal status + BLOCKED outcome | Explicit eligible operator recovery only |

Map projection to actual Phase 1 enum; migrate constraints if needed. COMPLETED includes honest research and needs-human-input outcomes. Never equate it with VERIFIED_CANDIDATE. Terminal states must not conceal unresolved resource cleanup.

### Transactions
READ COMMITTED; short transactions; lock jobs then runs for existing scheduled rows. Insert run and job atomically. Duplicate ID with matching canonical request/profile hashes returns existing record; mismatch rejects. Handle concurrent inserts using uniqueness and reread. All scheduling transitions update run projection atomically. No transaction spans model calls or Docker operations.

Claim only with free slot:
```sql
WITH next_job AS (
 SELECT run_id FROM jobs
 WHERE status='PENDING' AND available_at <= clock_timestamp()
 AND cancel_requested_at IS NULL AND execution_generation < max_attempts
 ORDER BY available_at,created_at,run_id
 FOR UPDATE SKIP LOCKED LIMIT 1
)
UPDATE jobs j SET status='RUNNING',worker_id=%(worker_id)s,
 execution_generation=j.execution_generation+1,
 heartbeat_at=clock_timestamp(),
 lease_expires_at=clock_timestamp()+interval '60 seconds',
 updated_at=clock_timestamp()
FROM next_job n WHERE j.run_id=n.run_id RETURNING j.*;
```
Parameterize duration. Update runs in same transaction. Spawn after commit; spawn failure enters recovery. Worker identity unique per attempt, not PID alone.

## 4. Leases and ownership
Lease is time-limited permission, renewed by heartbeat. Expiry permits recovery, not immediate reassignment. Database clock is authoritative; local monotonic deadlines enforce fail-closed behavior. Default lease 60s, heartbeat 15s, poll 2s.
```sql
UPDATE jobs SET heartbeat_at=clock_timestamp(),
 lease_expires_at=clock_timestamp()+interval '60 seconds',
 updated_at=clock_timestamp()
WHERE run_id=%(run_id)s AND status='RUNNING'
 AND worker_id=%(worker_id)s AND execution_generation=%(generation)s
 AND lease_expires_at > clock_timestamp() AND cancel_requested_at IS NULL;
```
Zero rows means ownership lost. Never renew expired lease. Supervisor renews live owned children on separate connection; bounded execution deadlines prevent hung workers renewing forever. Worker checks ownership at startup, stage boundaries, before guarded tools/costly operations. Authoritative result and usage writes validate owner, generation, status, lease and cancellation in the same transaction. A pre-call check alone cannot fence external actions.

Replace global run lock with per-run session advisory lock on dedicated child connection; stable namespaced key. Keep health probe. Distinct singleton supervisor lock prevents multiple dispatchers; loss triggers shutdown. Advisory lock release after DB disconnect does not prove old worker stopped.

### Process containment
Deploy under systemd or equivalent verified Linux service containment; stop entire service cgroup on restart. Each worker has dedicated process group; signal readiness after containment and per-run lock. Track handles, not bare reused PIDs. Terminate descendants and reap; Docker daemon resources need separate reconciliation. Confirm previous execution stopped before replacement. If uncertain, BLOCKED. Do not enable automatic recovery without verified containment.

### Supervisor loop
Reconcile prior executions before dispatch. Reap children, handle cancellations/deadlines, renew leases, reconcile failures, claim while capacity permits, wait. Cleanup must not block other heartbeats; use bounded cleanup task if necessary. Count recovering live resources against capacity. Separate DB connections, bounded calls, no busy waiting. On DB outage stop dispatch immediately and terminate within conservative remaining lease window, earlier if ownership cannot be confirmed.

## 5. Recovery and cancellation
1. Atomically move RUNNING to RECOVERING and run to INTERRUPTED; retain prior owner/generation.
2. Stop and confirm old process group/service containment. Normal shutdown SIGTERM then bounded SIGKILL escalation; ownership loss requires prompt termination.
3. Remove only attempt-owned containers/networks/volumes/workspaces; verify cleanup. Never global prune.
4. Validate committed result, checkpoints, artifact integrity, request/profile/workflow compatibility. Already committed terminal result is reconciled without rerun. Uncommitted result file is not authoritative; validate identity, generation, evidence and cancellation before adoption, otherwise replay safely.
5. Cancellation -> CANCELLED after cleanup; unsafe/incompatible -> BLOCKED; retryable with remaining attempts/budget -> PENDING with backoff and cleared ownership; otherwise FAILED or honest terminal outcome.
6. New claim increments generation and restores durable state.

Recovery is idempotent. Startup handles abandoned claims, RECOVERING rows and terminal leftover resources. No new execution until exclusion proven; existing PostgresSaver remains unchanged. Do not attempt custom distributed fencing of checkpoints.

Pending cancellation atomically marks terminal. Running cancellation sets durable cancel_requested_at and triggers recovery. Completion and cancellation serialize on job row; first committed decision wins. Write immutable result artifact then commit runs.result_ref/outcome and job terminal state atomically under ownership check. Late worker cannot overwrite authoritative result. Cleanup failure must remain visible and block unsafe reuse. Preserve Phase 1 verdict validator.

| Failure | Policy |
|---|---|
| Worker crash, abandoned claim, transient infrastructure | Recover/retry if eligible |
| Temporary model error | Existing bounded operation retry |
| Cannot reproduce | Honest research outcome |
| Verification failure | Existing workflow retry |
| Budget exhausted | Honest terminal result, no retry |
| Invalid profile, access denied, security violation | Block |
| Incompatible checkpoint or uncertain cleanup | Block |
| Cancellation | Cancel after cleanup |

Max attempts three including interrupted deployments. Retry delay 10s exponential capped 120s. Explicit resume only after cause resolved, exclusion confirmed and budget/attempts remain; exhausted runs require new authorized run. Shutdown stops claims, drains 30s, terminates remaining workers with 15s grace, reconciles/requeues; leave durable RECOVERING if cleanup incomplete. Closing waiting CLI does not cancel.

## 6. Checkpoints, artifacts and budgets
Continue thread_id=run_id. Preserve pinned commit, request/profile hashes, workflow version and frozen reproduction. Restore only checkpoint-referenced validated patches/artifacts, not partially modified workspace. Replay interrupted stage as needed; model calls are not exactly-once. Repeat deterministic verification if reconstructed environment invalidates evidence.
```text
workspaces/<run_id>/attempt-<generation>/{baseline,reproduction,candidate}
artifacts/<run_id>/attempts/<generation>/...
```
Immutable logical artifact references across attempts; retain existing atomic writes, SHA-256, permissions and symlink checks. Old attempts cannot overwrite new outputs. Pruning excludes active/recovering/blocked-owned resources and retained checkpoint/result references; coordinate with lifecycle transactions.

Cumulative budget across attempts. Persist conservative reservations before expensive operations; reconcile known usage, retain uncertain reservations after crash. Persist active time at bounded intervals; exclude queue wait. Preserve existing tool/cost/hypothesis/fix/recursion limits. Never reset on retry.

## 7. Sandbox design
Two trusted profile-selected modes: existing single-container Docker runner and new Compose runner. Framework agnostic; approved argv commands, no agent-generated shell. One-time onboarding per repository; use approved sandbox-specific Compose or existing file only if compliant. No automatic arbitrary Compose rewriting.

### Compose policy
Unique project name per run/generation/environment (baseline/candidate reset). Explicit trusted file, project directory, env file; sanitize inherited environment and disable implicit overrides. Restrict include/config paths before resolution; validate resolved configuration before build/up. Reject unsupported features by default. Require private project-scoped internal networks and volumes; no external resources, fixed container names, host ports, privileged mode, host namespaces, devices, Docker socket, unsafe capabilities, arbitrary host binds or restart policies. Only confined workspace mounts. Pin approved images by digest; enforce CPU/memory/PID/disk/time limits, nonroot app execution. Dependency startup privileges require explicit review. Validate Dockerfile/build context, controlled build egress, no host credentials exposed to scripts. Docker alone is not sufficient for hostile arbitrary code; approved dedicated host/VM required.

Generate sandbox .env from approved template keys and overrides; never copy real .env or load Kubernetes secrets. Exclude generated env from patches, model context and logs. Runtime external egress blocked. Package installation uses restricted approved setup connectivity; if unavailable, block rather than allow unrestricted access. Approved local mocks/fixtures only; missing external dependency produces honest limitation.

### Lifecycle
Pinned snapshot -> validate profile/config -> verify `NetworkPolicy` setup constraints (prebuilt pinned images/cached deps with `allow_egress_in_setup: false`; fail closed on unfilterable host egress) -> resolve `docker compose config --format json` -> persist `ComposeOwnershipRecord` before creation -> build (`--pull=never --network=none` when build present) & `up -d` with Orrry label/limit/`internal: true`/read-only override file -> dependency readiness (`pg_isready -h 127.0.0.1` for TCP check) -> approved setup/migrations/seeds/start commands -> workflow tools in isolated internal network -> fresh equivalent stack per baseline/candidate verification gate -> `down --volumes --remove-orphans` + label/volume verification -> cleanup. `up -d` alone is not readiness. Failed cleanup blocks reuse (`BLOCKED` + slot held).

### Verification
Fresh equivalent baseline/candidate dependency state, pinned images, same approved setup and frozen reproduction. Recreate ephemeral containers/volumes for critical gates. Read-only source during verification; confined writable build/test outputs. Rebuild candidate, never reuse stale dist. Baseline expected failure, candidate pass, required checks, nonzero tests, diff policy and independent review bound to candidate hash. Migration bugs require appropriate pre-upgrade schema fixtures. Flaky/non-equivalent tests cannot justify verified claim.

### Residency management pilot
Supplied Compose cannot run unchanged concurrently: fixed names, published ports, shared external network, mutable tags, restart policies and writable repository bind. Backend uses base Dockerfile stage without app startup. Approved sandbox config removes conflicts; omit pgAdmin unless needed. Use project-scoped database, rabbitmq, mailpit and backend; internal service DNS; independent volumes and local credentials. RabbitMQ DSN must match credentials (do not assume guest remote access). External file-service/frontend URLs need approved local substitutes or explicit limitation. Never call shared development services by default.

Illustrative approved setup (validate actual runtime):
```text
npm ci
npm run build
npm run migration:up:applications-for-stay
npm run migration:up:sales
npm run migration:up:notifications
npm run seed:run:applications-for-stay
npm run seed:run:sales
npm run start:prod  # managed process, only when required
```
Build before migrations because they reference dist. Validate seeder external dependencies and readiness. Message dispatch/handler scripts may be approved bounded commands or managed processes depending on behavior. Required checks initially npm test and npm run build; add e2e when validated. Existing lint --fix is mutating, not a verification check. Validate Jest reports/zero-test guard. Do not commit supplied credentials. Express/Next.js/React use same contract with repository-specific commands. Two bugs on same repo have independent clones, env, networks, volumes and checkpoints; share only approved immutable images/cache. Merge conflict/rebase/reverification belongs to Phase 4.

## 8. Repository profile
Extended Pydantic `RepositoryProfile` (`sandbox_mode: docker | compose`, defaulting to `docker` while preserving historical Phase 1 `canonical_hash()`). Implemented Compose shape:
```yaml
sandbox_mode: compose
compose:
  compose_file: compose.sandbox.yaml
  application_service: backend
  env_template: .env.example
  readiness_checks:
    - service: db
      command: [pg_isready, -h, 127.0.0.1, -U, postgres]
  setup_commands: []
  migration_commands: [[npm, run, migration:up]]
  seed_commands: [[npm, run, seed:run]]
  read_only_paths: []
checks:
  - name: unit-tests
    argv: [npm, test]
    required: true
allowed_write_paths: [modules/, test/]
network:
  allow_egress_in_setup: false
  allow_egress_in_runtime: false
```
Onboarding records repo URL/branch, approved config digest, env overrides, setup/migration/fixture/start/readiness commands, required checks, allowed writes and resource limits. Hash all trusted execution inputs, not only path strings. Store trusted config outside agent-writable tree. Reject incompatible profile on resume. No framework detection, plugin registry or onboarding UI.

## 9. Configuration
| Setting | Default |
|---|---|
| Concurrency | 2 |
| Poll | 2s |
| Lease | 60s |
| Heartbeat | 15s |
| Max attempts | 3 |
| Retry initial/cap | 10s/120s |
| Termination grace | 15s |
| Drain | 30s |
| Cumulative active budget | Existing 60min |

Validate positive values, heartbeat comfortably below lease and sufficient fail-closed termination margin. Static aggregate admission accounts for workers, dependency containers, setup and temporary verification environments. Reject oversized profiles; queue temporarily unavailable capacity. Enforce disk quotas or bounded monitored storage; document limitations. No dynamic bin packing. Validate defaults on actual host.

## 10. CLI
| Command | Behavior |
|---|---|
| validate | Existing validation |
| migrate | Versioned migrations |
| submit --input FILE | Durable idempotent submission; print run ID |
| worker --concurrency N | Singleton supervisor |
| jobs | List scheduling state, attempt, lease, sanitized error |
| status RUN_ID | Run/job/outcome/result reference |
| cancel RUN_ID | Durable cancellation |
| run --input FILE | Submit and wait, no direct execution bypass |
| resume RUN_ID | Explicit eligible requeue |
| abandon RUN_ID | Close eligible interrupted run after safe cleanup |
| prune-artifacts | Protected retention cleanup |

Preserve exit codes where applicable; document changed run semantics. Historical interrupted runs require explicit compatible adoption into scheduler. Future RabbitMQ consumer calls JobService.submit and ACKs after durable commit; Phase 4 implements integration. No manual CLI per production bug.

## 11. Source layout
Preserve existing organized packages. New files:
```text
docs/phase-2-lld.md
ai-engine/migrations/002_jobs.sql
ai-engine/src/orrry/
  domain/job_contracts.py
  storage/postgres_job_repository.py
  app/job_service.py
  app/worker.py
  app/worker_supervisor.py
  app/process_control.py
  workspace/compose_runner.py
```
Job contracts define states/ownership; repository owns SQL; JobService coordinates transactions; worker is spawn entrypoint; supervisor manages slots/leases/recovery; process control encapsulates Linux containment; Compose runner manages approved runtime. Extend existing run_contracts, config/engine, repository_profile, budget_guard, artifact_store, postgres_run_lock, postgres_run_repository, docker_runner, candidate_verifier, policy_gateway, workflow state/stages, run_orchestrator and CLI as needed. Preserve agent prompts and graph unless targeted recovery change necessary. Add tests in existing unit/integration directories. No generic repository/DI framework.

## 12. Operations
Redacted structured logs include run_id, generation, worker_id, stage, transition and reason. Record claims, heartbeat failures, recovery, cancellation, cleanup, budgets and terminal events. No secrets/raw model context. CLI exposes queue depth and ownership. Runbook documents deployment, startup reconciliation, blocked-job inspection, backup/restore, retention, DB/Docker outages. Restore DB and artifacts consistently. Update threat review for Compose/build trust, containment and concurrent isolation.

## 13. Implementation milestones
| Milestone | Deliverable and gate |
|---|---|
| 0 Baseline | Inspect source/docs; run unit, real PG/Docker/E2E; approved real-model benchmark or record blocker |
| 1 Scheduling | Migration, contracts, repositories, atomic submit/claim/transitions; concurrent SQL tests |
| 2 Ownership | Supervisor, spawn, locks, leases, containment; keep concurrency disabled until protections tested |
| 3 Recovery | Cancellation, retries, shutdown, checkpoint/artifact/budget consistency; SIGKILL and DB-loss tests; enable concurrency after isolation gate |
| 4 Compose | Trusted profile, config validation, readiness, setup/reset/cleanup; synthetic service-dependent fixture *(implemented & verified)* |
| 5 CLI | All entrypoints use JobService; historical compatibility |
| 6 Pilot | Approved residency configuration; simultaneous same-repo investigations |
| 7 Acceptance | Regression, fault injection, benchmarks, docs and security review |

Review one milestone at a time. Phase 1 handoff reported 56 unit tests passing; 11 of 12 integration tests skipped in latest environment; real-model benchmark pending. Do not claim skipped tests passed. Obtain company/provider approval before sending repository content to real model.

## 14. Test matrix and definition of done
| Scenario | Required result |
|---|---|
| Concurrent duplicate submission | One run/job; mismatched hashes rejected |
| Concurrent claim | Exactly one owner |
| Five jobs, two slots | At most two active executions |
| Crash after claim before spawn | Recover abandoned claim |
| SIGKILL during investigation/implementation | Restore compatible checkpoint/artifacts |
| Crash after result file before commit | Validated reconciliation or replay |
| Crash after terminal commit | No duplicate execution |
| Supervisor SIGKILL/restart | Old processes excluded before resume |
| Expired lease with live worker | Terminate and cleanup before new claim |
| Stale heartbeat/result/usage | Rejected |
| DB outage | Stop dispatch, bounded fail-closed termination |
| Docker unavailable | Unsafe recovery blocked |
| Cancellation vs completion | Serialized winner, no late result |
| Cancellation during recovery | Cleanup then cancel |
| SIGTERM ignored | Escalate and confirm termination |
| Retry exhaustion | Terminal, no infinite loop |
| Profile/workflow changed | Incompatible resume blocked |
| Two same-repo Compose runs | No shared writable data/network/ports |
| Cleanup one run | Other unaffected |
| Unsafe Compose/build | Reject before execution |
| External service access | Blocked, honest fallback |
| Dirty baseline/candidate state | Fresh equivalent fixtures |
| Disk/resource exhaustion | Queue or fail safely |
| Active artifact pruning | Rejected |
| Budget across crash | No reset or unsafe refund |
| Historical Phase 1 records | Readable; no scheduler bypass |
| Verification regressions | All pass; no false verified claims |

Use real PostgreSQL, Docker and Linux processes for concurrency/fault tests. Evaluate synthetic known bugs with hidden tests; compare verified-fix rate, false verified claims, regression rate and useful fallback rate with baseline. Record skipped tests and reasons. Acceptance requires demonstrated isolation, durable scheduling, safe recovery/cancellation, honest verification, operational documentation and no unresolved critical security defects.

## 15. Documentation and guardrails
Preserve phase-1-lld.md. Review requirements.md and architecture.md; amend only actual inconsistencies (notably Compose strategy and scheduled CLI semantics) with explicit rationale and approval. Update CLAUDE.md, README.md, runbook.md and threat-review.md as implementation proceeds. No silent dependencies or system installations. Inspect actual source before finalizing SQL types, enum mappings, CLI flags, artifact references and profile fields. Report blockers and propose smallest safe change. No implementation beyond agreed milestone without review.

## 16. Open validation items
Actual Phase 1 source and live test results; Linux containment configuration; host resource capacity; Compose version and supported restricted configuration; residency build/setup, migrations/seed external dependencies, readiness and e2e; approved model/provider and company data policy. Resolve at relevant milestone before enabling affected functionality. This is a design baseline, not evidence of implementation or production validation.
