# Orrry Phase 1 — Operator Runbook

**Companion:** [phase-1-lld.md](phase-1-lld.md) v3.0, [threat-review.md](threat-review.md)

---

## 1. Prerequisites & Pilot Gates

Before running against any company repository (`PILOT-01`–`PILOT-10`):
1. Security and repository-owner sign-off for the chosen LLM provider/model (data retention, training exclusion, region).
2. Dedicated execution runner host (separate from production and developer workstations) with Docker available and non-root execution enabled.
3. Operator-reviewed repository profile in `profiles/<repository_id>.yaml` with pinned `runtime_image@sha256:...` and scoped read-only Git token supplied out-of-band.

---

## 2. Environment Setup & Migrations

```bash
cd ai-engine

# 1. Start local development PostgreSQL (for local testing)
docker compose up -d --wait

# 2. Export PostgreSQL DSN and install Python dependencies
export ORRRY_DATABASE_DSN="postgresql://orrry:orrry_local_dev@localhost:5433/orrry"
uv sync --locked

# 3. Apply numbered SQL migrations and initialize LangGraph checkpoint tables
uv run orrry migrate
```

---

## 3. Normal Operations

### Validate Request & Repository Profile
```bash
uv run orrry validate --request path/to/request.json
```
Exit codes: `0` valid, `2` validation/config error, `4` database/lock error, `5` sandbox/runtime error, `130` interrupted.

### Run, Check Status, Resume, and Abandon
```bash
# Execute a single exclusive run (holds PostgreSQL AdvisoryRunLock)
uv run orrry run --request path/to/request.json

# Inspect persisted run state
uv run orrry status --run-id run-001

# Resume an interrupted run after crash/restart (refuses if profile or workflow version changed)
uv run orrry resume --run-id run-001

# Mark a stuck RUNNING or INTERRUPTED run as CANCELLED (only when lock is free)
uv run orrry abandon --run-id run-001
```

---

## 4. Artifact Retention & Cleanup

```bash
# Preview expired artifact directories older than 30 days
uv run orrry prune-artifacts --older-than-days 30 --dry-run

# Delete expired artifact directories
uv run orrry prune-artifacts --older-than-days 30
```

---

## 5. Emergency Kill Switch & Incident Response

1. **Stop active run:** Send `SIGINT` or `SIGTERM` to the `orrry` process. `RunService` converts `SIGTERM` to `KeyboardInterrupt`, marks the run `INTERRUPTED`, and removes managed containers for that run.
2. **Force-clean orphaned containers/networks/volumes on runner:**
   ```bash
   docker ps -a --filter label=orrry.managed=true
   docker rm -f $(docker ps -aq --filter label=orrry.managed=true)
   docker network rm $(docker network ls -q --filter label=orrry.managed=true)
   docker volume rm -f $(docker volume ls -q --filter label=orrry.managed=true)
   ```
   Compose attempt stacks also carry `orrry.compose_project` and `com.docker.compose.project` labels, and `ComposeSandboxRunner` writes pre-creation ownership records under `var/artifacts/<run_id>/attempts/<gen>/compose_projects/`.
3. **Revoke credentials:** Rotate or revoke the scoped Git read-only token and LLM API key environment secret immediately if secret exposure is suspected.
4. **Human review:** Every exported `VERIFIED_CANDIDATE` patch in `var/artifacts/<run_id>/patches/` requires human review before manual commit/MR creation.

---

## 7. Compose Sandbox Operations & Capacity Notes (Milestone 4)

- **Profile contract:** Set `sandbox_mode: compose` and configure `compose:` in `profiles/<repository_id>.yaml` (`compose_file`, `application_service`, `env_template`, `env_overrides`, `readiness_checks`, `setup_commands`, `migration_commands`, `seed_commands`, `start_service_commands`, `read_only_paths`).
- **Offline setup requirement:** Unprivileged Docker Compose cannot filter per-host setup egress (`allowed_setup_hosts`). Use prebuilt `@sha256:` pinned images and vendored/cached dependencies with `network.allow_egress_in_setup: false`; `ComposeSandboxRunner` fails closed when `allow_egress_in_setup: true`.
- **Database readiness checks:** For PostgreSQL containers, configure readiness probes with TCP host checks (`["pg_isready", "-h", "127.0.0.1", "-U", "postgres", "-d", "<db>"]`) rather than Unix-socket defaults so readiness does not succeed prematurely during initial `initdb`.
- **Capacity & cleanup failures:** Measured live Docker overhead on the pilot Linux host (14 GiB RAM host, 3.528 GiB Docker Desktop VM) for two concurrent lightweight Node.js + PostgreSQL 17.4 stacks was ~67 MiB total container memory (~10.3 MiB per app container, ~23.0 MiB per PostgreSQL container). If teardown of containers, networks, or volumes fails, recovery leaves the job `BLOCKED` and retains its worker capacity slot until operators resolve Docker orphans and unblock/clean manually.

---

## 6. PostgreSQL Backup & Restore Drill

```bash
# Backup (logical dump of runs + LangGraph checkpoint tables)
pg_dump "$ORRRY_DATABASE_DSN" --format=custom --file="orrry-backup-$(date +%F).dump"

# Restore verification into a clean test database
createdb orrry_restore_drill
pg_restore --dbname="postgresql://orrry:orrry_local_dev@localhost:5433/orrry_restore_drill" \
  --clean --if-exists orrry-backup-$(date +%F).dump

# Verify row counts and run status
ORRRY_DATABASE_DSN="postgresql://orrry:orrry_local_dev@localhost:5433/orrry_restore_drill" \
  uv run orrry status --run-id <known-run-id>
```
