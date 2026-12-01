# Orrry — Phase 1 LLD
Version 3.0 | 2026-12-01 | Proposed internal pilot baseline

## 1. Decision and scope
Build a single-operator, production-oriented internal pilot, not a general-purpose autonomous coding platform. Accept an authorized backend bug and produce an independently checked patch or evidence-backed report. No push, MR, deployment or production access. CLI is the initial adapter; later Asana/Express/RabbitMQ invoke the same service. Start with one approved Node/TypeScript repository and one approved model. Company security and repository-owner approval are prerequisites, not assumed. This revision supersedes v1.1 and v2.0; companion documents are requirements.md v2.2 and architecture.md v1.1.

## 2. Senior engineering review
| Previous decision | Revised decision | Rationale |
|---|---|---|
| Agent topology | Three specialized agents sharing one factory and model; planning within implementation; deterministic fallback | Distinct objectives, permissions and evaluation without separate services |
| Many ports, factories, registries | Concrete modules, constructor injection at external boundaries | No hypothetical providers |
| SQLAlchemy plus Alembic plus psycopg | psycopg and numbered SQL migrations for small run schema | Avoid redundant persistence layers |
| Generic operations journal | Replay-safe stage boundaries and immutable artifacts | Avoid building a workflow engine alongside LangGraph |
| Arbitrary shell and tool registry | Small static tool set with centralized policy | Easier audit and enforcement |
| Rebase in engine | Pin commit; publisher checks freshness later | Separate investigation from publication |
| Docker on developer machine | Dedicated company-approved disposable VM/runner with Docker | Reduce corporate blast radius |
| Resume arbitrary interrupted tool | Restart interrupted stage from clean inputs | Predictable recovery |

## 3. Architecture
```mermaid
flowchart TD
 CLI --> S[Run service]
 S --> G[LangGraph]
 G --> A[Investigation agent]
 G --> B[Implementation agent]
 G --> C[Read-only review agent]
 A --> T[Restricted tools]
 B --> T
 C --> T
 G --> K[Approved Markdown skills]
 T --> X[Isolated execution runner]
 G --> V[Independent verifier]
 V --> X
 G --> P[(PostgreSQL checkpoints)]
 S --> P
 S --> F[Private persistent artifacts]
 V --> F
```
One Python application, one trusted PostgreSQL instance, one persistent private artifact volume, one dedicated execution runner. No HTTP server, queue, distributed scheduler, vector DB, MCP or agent-to-agent messaging. Python 3.12, uv, Pydantic, LangGraph, LangChain model/tool integration, psycopg 3, langgraph-checkpoint-postgres, Docker/Compose, Git, ripgrep, standard logging, pytest, Ruff. Pin versions and image digests after integration smoke tests. Prefer synchronous implementation for one run; subprocess/model timeouts mandatory. Do not add async merely for future concurrency.

## 4. Code layout
```
ai-engine/
  pyproject.toml
  uv.lock
  src/orrry/
    cli.py           # validate, run, resume, status, cancel/abandon
    config.py        # trusted config and secrets references
    models.py        # Pydantic contracts
    service.py       # lifecycle and single-run lock
    workflow.py      # graph, routing and stage boundaries
    agents/          # shared factory and three role configurations
    tools.py         # static tools, policy, audit and budgets
    sandbox.py       # Git preparation and isolated command execution
    verification.py  # independent test and diff checks
    persistence.py   # run SQL and checkpoint setup
    artifacts.py     # private atomic writes and hashes
    skills.py        # approved skill loading and hashes
    budget.py        # shared persistent usage limits
    prompts/
      investigate.md
      fix.md
      review.md
  migrations/001_runs.sql
  skills/            # operator-reviewed Markdown guidance
  profiles/          # approved, versioned repo configuration
  tests/{unit,integration,e2e}/
  benchmarks/        # evaluator-only fixtures outside agent access
```
Split modules when complexity warrants. No empty scaffolding. Use functions and typed data classes; interfaces only when needed for tests or actual alternate implementations. Inject model, runner and storage dependencies into service/graph construction. No custom generic tool framework.

## 5. Contracts
Request (strict Pydantic, reject unknown fields, bounded strings/lists):
```json
{"schema_version":1,"run_id":"run-001","repository_id":"booking-service","issue":{"id":"BUG-123","title":"Duplicate reservation","description":"Concurrent requests reserve the same bed","expected_behavior":"Only one succeeds","reproduction_steps":[],"acceptance_criteria":[]}}
```
Repository ID maps to operator-approved remote, branch, execution profile and access policy; no arbitrary URL/path/command from ticket. Optional approved commit override must belong to allowed repository/ref. Store canonical request hash; same ID/different input rejected. Resolve immutable base SHA at initialization. Missing details are reported, never invented as requirements. No credentials in request.

Result: schema_version, run_id, issue_id, outcome, summary, base_commit, candidate_hash (nullable), evidence_refs, reproduction_status, patch_ref (nullable), checks[], usage, limitations[], questions[]. Check fields: name, status (PASS/FAIL/ERROR/SKIP), required, duration, evidence_ref. Outcomes VERIFIED_CANDIDATE, RESEARCH_COMPLETED, NEEDS_HUMAN_INPUT, BLOCKED, FAILED, CANCELLED. Already passing baseline is not proof of already-fixed bug; report as inconclusive unless independently established. No MR success outcome. Trusted code computes hashes, test results and final outcome; agent supplies hypotheses and summaries only.

## 6. PostgreSQL and lifecycle
Use PostgreSQL from day one for checkpoints and minimal operational records. Do not duplicate graph state in relational tables. Checkpointer owns its schema and migrations; application uses numbered SQL migrations with recorded versions, applied by deployment operator. Separate roles/database or tested schema isolation. No sandbox access to trusted DB. Backups and restore drill required.
```sql
CREATE TABLE runs (
 run_id text PRIMARY KEY,
 request jsonb NOT NULL,
 request_hash text NOT NULL,
 profile_hash text NOT NULL,
 workflow_version text NOT NULL,
 status text NOT NULL CHECK(status IN ('RUNNING','INTERRUPTED','COMPLETED','FAILED','CANCELLED')),
 outcome text,
 base_commit text,
 result_ref text,
 usage jsonb NOT NULL DEFAULT '{}',
 created_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now()
);
```
Run metadata is a lifecycle projection; graph checkpoints are authoritative for stage progress. Store model/prompt/profile versions in run manifest. Use a dedicated PostgreSQL session advisory lock for one active run per installation, held for whole execution; reject second run/resume. If lock connection is lost, stop execution and require operator reconciliation; lock alone does not fence external processes. Before any new/resumed run, verify no orphaned execution remains on runner; if runner cannot be reached, fail closed. No automatic takeover or multi-host workers in Phase 1. Later scheduler requires leases/fencing.

## 7. Workflow and state
```mermaid
flowchart TD
 I[Initialize and load approved skills] --> A[Investigation agent]
 A --> E{Evidence gate}
 E -->|Sufficient| F[Implementation agent: plan and fix]
 E -->|Retry within budget| A
 E -->|Exhausted| R[Evidence report]
 F --> V[Independent verification]
 V -->|Pass| C[Read-only review agent]
 V -->|Retry within budget| F
 V -->|Exhausted or inconclusive| R
 C --> Q{Review gate}
 Q -->|No unresolved blockers| O[Finalize verified candidate]
 Q -->|Actionable blocker and budget| F
 Q -->|Exhausted or invalid review| R
 R --> N[Finalize nonverified report]
```
All nodes may terminate for cancellation, blocked environment or missing human input. No autonomous supervisor or agent-to-agent messages. One synchronous Python process, one shared LangChain create_agent factory, separate prompts, fresh bounded message contexts and role-specific tools. The model is configurable; no requirement for three providers. Parent graph owns routing and retry limits.

| Stage | Input | Output | Authority |
|---|---|---|---|
| Initialize | Validated request/profile | Pinned SHA, skill manifest, sandbox snapshot | Trusted code |
| Investigation | Issue, approved skills, baseline, prior evidence | Findings: hypotheses, root cause, reproduction artifact and evidence IDs | Read baseline; write reproduction only |
| Evidence gate | Findings and actual test evidence | Pass/retry/report | Trusted verifier runs frozen reproduction on baseline; semantic assessment cannot substitute for actual failure |
| Implementation | Issue, findings, frozen reproduction, previous failures | Plan summary, candidate patch, risks | Candidate writes only; no trusted test or policy changes |
| Verification | Candidate hash, frozen test, profile | Check results and integrity verdict | Trusted code, fresh environments |
| Review | Original issue, base/candidate diff, relevant code, check evidence | Structured verdict and findings | Read-only, independent context; no inherited implementation conversation |
| Finalize | Validated checks, review and evidence | Result and manifest | Trusted code |

Review findings include severity (blocking/nonblocking), category, file/line when applicable, evidence, explanation and recommendation. Review verdict is APPROVED, CHANGES_REQUIRED or INCONCLUSIVE. Validate schema and references; malformed or unavailable review cannot pass. Review cannot override failed checks; any candidate change invalidates previous verification and review. Human review remains mandatory. Fallback is deterministic report generation with optional bounded summary call, not a fourth agent.

State: request, base SHA, profile/workflow/model/prompt/skill versions, phase, findings, evidence IDs, immutable reproduction ref/hash, candidate patch ref/hash, attempt counters, verification and review results tied to candidate hash, outcome. Store structured Pydantic outputs as serializable values; large logs/source outside checkpoint; no live clients or credentials. Use thread_id=run_id and durable parent-stage checkpoints; validate synchronous saver behavior with pinned dependencies. Nested tool calls are not individually resumable. Resume unfinished stages from clean inputs as in section 8.

## 8. Recovery and idempotency
Run service creates run record before graph invocation. On restart acquire lock, reconcile runner and persisted status, validate request/profile/workflow versions and artifact hashes. Refuse incompatible resume; start a new run with explicit operator approval. Restart unfinished stage from immutable inputs: initialize from pinned snapshot; investigate from clean baseline; fix from last completed candidate patch (or baseline); verify in fresh environments; review from the exact verified candidate hash. Never replay arbitrary shell effects. Completed stage outputs are content-addressed and immutable; publish artifact atomically before checkpoint reference. Orphan artifacts are harmless and cleaned later. Persist usage reservations before model/tool calls; uncertain calls count against budget. Checkpoint and run row are not one transaction: terminal checkpoint/result manifest can repair stale run row; finalization idempotently writes same result reference. Missing snapshot or corrupt artifacts block resume. On cancellation terminate runner process tree, persist report; after crash mark interrupted only after exclusive lock and orphan cleanup. Manual resume only. No promise of exact tool-level continuation.

## 9. Execution and security boundary
Use a dedicated company-approved execution VM/runner, separate from production and trusted control services. Docker is defense in depth, not a sufficient hostile-code boundary. Only approved repositories; treat code, issue text, dependencies and tool output as untrusted. No privileged containers, Docker socket, host home, production credentials or LLM keys inside execution environment. Non-root, dropped capabilities, resource/PID/disk limits, timeouts, restricted mounts, no public inbound ports. Runtime egress denied except isolated test services; setup registry access explicitly allowlisted, pinned dependencies/images, no unrestricted install scripts on trusted host. Git clone uses read-only scoped credentials outside agent environment; remove credentials and remote auth before execution. No production DB or real customer data; synthetic fixtures only. Restrict agent to repo snapshot and permitted history. Company must approve source transmission to selected model, retention/training terms, region and access; redact sensitive data before model/log calls, minimize context, block known secrets; redaction is not a guarantee. Restrict artifacts/checkpoints to authorized operators, encrypt storage and transport, configure retention and deletion including backups. Prompt instructions are not security enforcement. Fail closed on missing policy, unavailable runner or denied operations.

## 10. Trusted repository profile
Operator-owned config, not agent-editable. Example:
```yaml
repository_id: booking-service
remote: https://gitlab.example.com/team/booking-service.git
base_branch: develop
runtime_image: approved-node-image@sha256:<approved-digest>
setup: [[npm, ci]]
checks:
  - {name: unit, argv: [npm, test], required: true}
  - {name: build, argv: [npm, run, build], required: true}
services: [postgres-test]
skills: [common/testing, backend/nestjs, projects/booking/business-rules]
```
Actual profile must specify fixture/reset commands, test selection, health checks, allowed write paths, command timeouts and network/resource policy. Resolve from trusted config; validate and hash. Per-run baseline, reproduction and candidate workspaces. Fresh test DB for baseline and candidate with equivalent fixtures. Snapshot base source outside agent write access. No live pull/rebase mid-run; result records exact base SHA; later publisher handles upstream changes and re-verification.

## 11. Tools and agent behavior
Static LangChain tools: list_files, read_file, search_code, read_history, write_reproduction, apply_patch (implementation only), run_check, inspect_diff. Add test DB read tool only if first repo needs it. No generic host shell; approved command IDs/validated arguments mapped to argv; execute inside isolated runner. If exploratory shell becomes necessary, require security review and constrain it to disposable sandbox; cannot claim read-only source if shell can write it. Central wrapper validates paths (including symlinks), role, budget, timeout and output size; records tool call ID, status and artifact hash. Read-only baseline mount and separate writable reproduction directory; candidate writable only in fix stage. Tool outputs untrusted; evidence references generated by trusted wrapper, not invented by model. Agent may request missing info; no automatic external actions. Agent instructions: investigate before fix, distinguish hypotheses from observations, use smallest fix, never weaken tests or change policy, stop on budget. Model selection configurable but one approved implementation initially.

## 12. Verification and publication boundary
Freeze reproduction test and hash before fix. Run on clean pinned baseline (must fail for intended assertion, not setup error), then identical test on clean candidate (must pass). Run required existing suites/build/lint as profile specifies. Detect skipped/no tests, setup failures and changed assertions. Compare baseline failures; unresolved required checks prevent verified status. Inspect actual diff including untracked files, disallow changes to trusted verification config, credentials and unauthorized paths. Review test/build configuration changes and suspicious behavior; block or require human review. Run verifier outside agent control with independent fixture and test harness. Required independent read-only review flags correctness, security, concurrency, scope and side-effect risks. Unresolved blocking findings or inconclusive review prevent verified status; no LLM can override checks. Candidate code can still manipulate runtime behavior; hidden tests and human review remain mandatory before company adoption. Verified means checks passed, not proof of correctness. Export patch + base SHA + evidence; never push or merge. No speculative patch labeled verified.

## 13. Budgets and failure handling
Provisional configurable pilot limits: 60 minutes active execution, 150 tool calls, 3 fix attempts, 1 active run, $5 estimated model cost. Also cap model calls/tokens, context size, output bytes, disk and graph recursion; reserve finalization time. Persist cumulative usage across resume; estimated cost is not hard billing cap. Retry transient model/network failures with bounded backoff; invalid output bounded correction. Test failure is observation; infrastructure failure is separate. Timeout kills process tree; cleanup runner resources; if cleanup fails block new run and alert operator. On budget exhaustion return evidence report without further model calls if necessary. Do not retry non-idempotent actions blindly.

## 14. Artifacts and operations
Private persistent volume per run: request/profile manifest, evidence, frozen reproduction, candidate patch, check results, result.json, report.md and structured logs. Atomic writes, SHA-256 and size; no secrets in logs; protect checkpoint content as source code. Structured events run_id, stage, tool ID, duration, error class, model usage. No hidden reasoning logging. Operator CLI: validate, run, resume, status, abandon (cleanup interrupted run). Document exit codes and cancellation. Deployment: pinned image/lockfile, CI lint/type/test/security scans, migration and rollback procedure, dedicated service identity, restricted DB/runner network, backup/restore, disk and failure alerts, retention job, incident/kill-switch runbook. Operator can stop runner and revoke model/Git credentials. No public endpoint in pilot. Company approval required before actual internal use.

## 15. Implementation sequence
1. Foundation: contracts, config, CLI, logging, one approved repo/profile and threat review.
2. Persistence: SQL migration, saver smoke test, run lock, artifact store, mocked graph crash/resume test.
3. Runner: pinned snapshot, isolated test services, trusted commands, cleanup and security tests.
4. First vertical slice: model + static read tools, approved skills, investigation and reproduction on one known bug.
5. Implementation agent, independent verifier and review agent; end-to-end patch/report.
6. Recovery, budgets, cancellation, operator runbook and CI; benchmark and pilot review.
Build only modules required by each slice. No time estimate until repository and runner constraints are known.

## 16. Acceptance and rollout gates
Engineering gate: request validation, no concurrent runs, no original repo writes, no unauthorized network/secret access, pinned snapshot, verified RED/GREEN, required checks, useful failure report, persistent state and artifacts, kill/restart at each stage, orphan cleanup, DB restore, budget enforcement, security tests including path traversal/prompt injection and shell bypass. Benchmark five controlled cases then at least ten representative historical bugs with future fixes/history and hidden tests inaccessible to agent. Evaluate independent fix rate, false verified claims, regression, cost, duration, recovery and useful fallback; report denominators. Measure investigation RCA/reproduction accuracy, implementation fix rate conditional on valid findings, reviewer defect detection and false blockers using seeded defects. Compare three-role harness against a single-agent baseline on the same cases and comparable budgets; record trade-offs. Hide future commits, refs and evaluator files from agent tools. Proposed pilot gate: zero observed false verified claims and unauthorized actions in benchmark, no unresolved critical security findings; agree minimum useful fix rate and cost with team before rollout. Small sample is not proof of safety. Human reviews every patch. Start with one repository and operator; expand only after measured results and security sign-off.

## 17. Open decisions and limitations
Company-approved model/provider and data policy, execution VM/runner ownership, repository profile, secrets manager, retention, budget, benchmark thresholds and deployment owner need confirmation. Exact library compatibility and checkpoint semantics require smoke tests. Dedicated runner and PostgreSQL are deliberate recommendations, not confirmed company infrastructure. Phase 1 is an internal pilot, not a fully automated production service. Asana/RabbitMQ/GitLab MR, multi-worker scheduling, leases/fencing, automatic recovery and browser automation remain later phases. Companion HLD and SRS are updated in this release. The three-role topology is the selected implementation baseline, not a measured superiority claim.

## 18. Skills and integration boundaries
Approved Markdown skills are version-controlled in the trusted harness repository, separate from agent-editable target code. Profile lists explicit skill IDs; loader resolves under an approved root, rejects traversal/symlinks outside root, validates size and hashes content. Record skill versions in manifest and resume compatibility checks. Load common testing/coding guidance plus relevant project rules; no dynamic skill discovery, execution, vector store or marketplace. Skills provide context, not authorization. Conflicts with policy fail closed; stale or contradictory business rules require operator clarification. Test skill usefulness on representative cases.

Use native LangChain typed tools and one shared policy wrapper, not a custom registry. Future approved MCP clients use the same policy/audit/budget boundary; no MCP servers, parallel subagents or production telemetry access in Phase 1. The review role has only read/search/diff and evidence-read tools; no arbitrary command execution.

## 19. Reference and decision provenance
User-provided inspiration: [Building a Debugging Agent Harness at Uber](https://youtu.be/iVCDIOf7vXw). This design adopts the general harness pattern, specialized roles and skills discussed in our design review; it does not claim to reproduce Uber's implementation or independently verify the talk's reported metrics.
