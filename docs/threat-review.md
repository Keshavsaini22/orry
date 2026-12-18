# Orrry Phase 1 — Initial Threat Review (Foundation)

**Version:** 1.0 | **Date:** 2026-12-01 | **Scope:** Phase 1 Internal Pilot Foundation (`requirements.md` v2.2, `architecture.md` v1.1, `phase-1-lld.md` v3.0)

This document captures the baseline threat model and required security invariants established during the Foundation milestone before introducing persistence, Docker execution, or LLM tool calls.

---

## 1. Trust Boundaries

| Boundary | Trusted Side | Untrusted Side | Control Mechanism |
|---|---|---|---|
| **Operator input / ticket payload** | Trusted engine config & repo profiles | `RunRequest` JSON, issue descriptions, comments, links | Strict Pydantic schemas (`extra="forbid"`), bounded string/list lengths, safe identifier regexes, explicit operator-approved `repository_id` lookup only. |
| **Repository profile loading** | Operator-controlled `profiles/` directory | Supplied `repository_id` | Reject `..`, slashes, symlinks, and mismatched `repository_id`; validate pinned `@sha256:` image digests; never accept commands/URLs from `RunRequest`. |
| **Execution sandbox (Milestone 3+)** | Trusted host / PostgreSQL / artifacts / LLM credentials | Repository source, tests, package install scripts, tool stdout/stderr | Dedicated disposable VM/runner with non-root containers, dropped capabilities, PID/CPU/RAM/disk/time limits, no Docker socket, no host mounts, no production/LLM credentials inside container, runtime egress denied. |
| **LLM & Prompt Context (Milestone 4+)** | Parent LangGraph workflow & static policy wrapper | Issue text, repository files, skills (context only), tool outputs | Policy enforced outside LLM; skills cannot grant permissions; read-only baseline vs. writable reproduction/candidate isolation; sensitive data redaction before logging/model transmission. |
| **Verification & Publication (Milestone 5+)** | Trusted verifier & deterministic outcome builder | Implementation agent edits & self-reported claims | `RunResult` validator prevents `VERIFIED_CANDIDATE` unless `base_commit`, `candidate_hash`, `patch_ref`, `REPRODUCED` status, passing required checks, and matching `APPROVED` review all exist. No auto-push/MR/merge in Phase 1. |

---

## 2. Key Threats & Mitigations

### T1: Arbitrary Repository / Remote Code Execution via Issue Metadata
* **Threat:** A malicious or malformed `RunRequest` injects a rogue Git URL, local `file://` path, or shell command.
* **Mitigation:** `RunRequest` accepts only `repository_id` (validated against `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`). Remote URLs, branch names, setup commands, and check `argv` lists exist exclusively in operator-owned `RepositoryProfile` YAML files (`config.py`), which also reject embedded URL credentials and require `https://`, `ssh://`, or `git@` remotes.

### T2: Path Traversal & Symlink Escape on Trusted Config / Profiles / Artifacts
* **Threat:** Traversal sequences (`../`) or symlinks read/overwrite arbitrary host files when resolving profiles, skills, or artifacts.
* **Mitigation:** `validate_safe_identifier()` and `validate_relative_path()` forbid `/`, `\`, `.`, `..`, and NUL bytes. `load_repository_profile()` verifies `not candidate.is_symlink()`, checks `resolved_candidate.parent == root`, and confirms regular-file status before reading.

### T3: Credential Leakage in Logs, Checkpoints, or Reports
* **Threat:** Database DSNs, LLM API keys, bearer tokens, or private keys appear in CLI output, structured logs, or persisted reports.
* **Mitigation:** `EngineConfig` stores only environment variable **names** (`database_dsn_env_var`, `api_key_env_var`, `secret_refs`), never raw secret values. `logging.py` wraps all formatters with `redact_secrets()`, scrubbing both configured env secret values and common credential patterns (Bearer tokens, URL passwords, PEM private keys, `token=`/`password=` pairs).

### T4: Supply-Chain Drift or Unpinned Runtime Environments
* **Threat:** Mutable container tags (`:latest`, `:20-alpine`) change silently between runs or introduce compromised images.
* **Mitigation:** `RepositoryProfile.runtime_image` enforces an immutable `@sha256:<64-hex>` digest at validation time.

### T5: False Verification Claims ("Speculative Success")
* **Threat:** Agent code marks an unverified or failing patch as `VERIFIED_CANDIDATE`, or claims red-green success after weakening tests.
* **Mitigation:** `RunResult` model validation enforces structural invariants (`VERIFIED_CANDIDATE` requires `REPRODUCED`, non-empty passing required checks, and an `APPROVED` review matching `candidate_hash`). In Milestone 4–5, frozen reproduction hashes and independent verifier execution outside agent control enforce these preconditions dynamically.

### T6: Multi-Service Compose Privilege Escalation, Host Escape, or Egress Bypass (Phase 2 Milestone 4)
* **Threat:** A Compose definition publishes host ports, sets `privileged: true`, adds Linux capabilities, uses `network_mode: host`, mounts `/var/run/docker.sock` or arbitrary host directories, pulls mutable image tags, includes external Compose files, or reads host secrets through `.env` interpolation.
* **Mitigation:** `ComposeSandboxRunner` enforces two-stage fail-closed validation (static source YAML check + resolved `docker compose config --format json` verification) before `build` or `up`, pairs the trusted unmodified source Compose file with an Orrry-generated override attaching `orrry.managed=true` labels, `internal: true` networks, resource limits, `no-new-privileges:true`, `cap_drop: ALL`, and `read_only: true` bind mounts during read-only verification, generates a private `0600` `.env` without host env leakage, and protects `compose_file`, `env_template`, and `read_only_paths` in candidate diff/tool guards.
* **Known Limitation:** Unprivileged Docker Compose cannot filter egress per allowed setup host domain/IP. `NetworkPolicy.allow_egress_in_setup=true` without `allowed_setup_hosts` is rejected at config validation, and `ComposeSandboxRunner.check_setup_network_policy()` rejects live setup egress, requiring prebuilt `@sha256:` pinned images or cached dependencies.

### T7: Cross-Attempt Resource Leaks & Unbounded Retry Spend (Phase 2 Milestones 2–4)
* **Threat:** Worker crash during Compose `build`/`up` or transient LLM `429`/`503` loops leaves dangling containers/volumes, stale processes, or unbilled spend.
* **Mitigation:** `ComposeSandboxRunner` persists `ComposeOwnershipRecord` JSON under artifacts before creating Compose resources, enabling cleanup by attempt/generation labels even after workspace deletion, and leaves jobs `BLOCKED` holding slot capacity if orphan verification fails. `BudgetRetryingChatModel` caps transient `429`/`503` retries at 2 retries (3 total attempts) with interruptible ownership/deadline checks and preserves conservative pre-call reservations on failed attempts without refunding uncertain usage.

---

## 3. Open Security Sign-Off Gates Before Live Pilot Usage

1. Company security & repository-owner approval for sending repository code to the chosen LLM provider (data retention, training, region).
2. Provisioning of the dedicated company-approved execution VM/runner with verified systemd cgroup delegation (`process_control.py` systemd scope mode) separate from developer laptops and production networks.
3. Operator key/secret management and artifact/backup encryption & retention policy.
