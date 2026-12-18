"""Unit tests for Compose RepositoryProfile schema, policy validation, and diff safety."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from orrry.ai.tools.policy_gateway import GuardedToolExecutor
from orrry.ai.tools.repo_handlers import WorkspaceToolKit
from orrry.config import (
    ComposeProfileConfig,
    ComposeReadinessCheck,
    ConfigError,
    NetworkPolicy,
    RepositoryProfile,
    load_repository_profile,
)
from orrry.config.engine import BudgetConfig
from orrry.security import RunBudgetEnforcer
from orrry.storage import ArtifactStore
from orrry.workspace import (
    ComposeSandboxRunner,
    DockerSandboxRunner,
    SandboxSecurityError,
    derive_compose_project_name,
    validate_candidate_diff,
    validate_resolved_compose_config,
    validate_source_compose_yaml,
)

PINNED_NODE = "node@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a"
PINNED_PG = "postgres@sha256:7062a2109c4b51f3c792c7ea01e83ed12ef9a980886e3b3d380a7d2e5f6ce3f5"


def _make_compose_profile() -> RepositoryProfile:
    return RepositoryProfile(
        repository_id="compose-svc",
        remote="https://gitlab.example.com/team/compose-svc.git",
        base_branch="main",
        runtime_image=PINNED_NODE,
        checks=[{"name": "unit", "argv": ["node", "--test", "tests/unit.test.mjs"]}],
        reproduction_runner=["node", "--test"],
        allowed_write_paths=["src/**"],
        sandbox_mode="compose",
        compose=ComposeProfileConfig(
            compose_file="docker-compose.orrry.yml",
            application_service="app",
            env_overrides={"NODE_ENV": "test", "PGHOST": "db"},
            readiness_checks=[
                ComposeReadinessCheck(service="db", command=["pg_isready", "-U", "postgres"])
            ],
            migration_commands=[["node", "scripts/migrate.mjs"]],
            seed_commands=[["node", "scripts/seed.mjs"]],
            read_only_paths=["prisma/schema.prisma"],
        ),
    )


def _valid_source_compose() -> dict[str, Any]:
    return {
        "services": {
            "db": {
                "image": PINNED_PG,
                "user": "70:70",
                "environment": {"POSTGRES_HOST_AUTH_METHOD": "trust"},
                "volumes": ["pgdata:/var/lib/postgresql/data"],
            },
            "app": {
                "image": PINNED_NODE,
                "user": "1000:1000",
                "working_dir": "/workspace",
                "command": ["node", "-e", "setInterval(()=>{}, 10000)"],
                "volumes": ["${ORRRY_WORKSPACE_DIR}:/workspace"],
            },
        },
        "networks": {"default": {"internal": True}},
        "volumes": {"pgdata": {}},
    }


def test_phase1_docker_profile_canonical_hash_is_backward_compatible() -> None:
    prof = RepositoryProfile(
        repository_id="legacy-repo",
        remote="https://gitlab.example.com/team/legacy-repo.git",
        base_branch="main",
        runtime_image=PINNED_NODE,
        checks=[{"name": "unit", "argv": ["node", "--test"]}],
    )
    from orrry.domain.validation import canonical_json_sha256

    raw_phase1 = prof.model_dump(mode="json")
    raw_phase1.pop("sandbox_mode")
    raw_phase1.pop("compose")
    assert prof.canonical_hash() == canonical_json_sha256(raw_phase1)


def test_profile_and_network_policy_validation() -> None:
    with pytest.raises(ValueError, match="allowed_setup_hosts"):
        NetworkPolicy(allow_egress_in_setup=True)

    with pytest.raises(ValueError, match="compose configuration is required"):
        RepositoryProfile(
            repository_id="bad-compose",
            remote="https://gitlab.example.com/team/bad-compose.git",
            base_branch="main",
            runtime_image=PINNED_NODE,
            checks=[{"name": "unit", "argv": ["node", "--test"]}],
            sandbox_mode="compose",
        )

    with pytest.raises(ValueError, match="prohibited"):
        ComposeProfileConfig(
            compose_file="compose.yml",
            application_service="app",
            env_overrides={"GEMINI_API_KEY": "secret"},
        )

    with pytest.raises(ValueError, match="interpolation"):
        ComposeProfileConfig(
            compose_file="compose.yml",
            application_service="app",
            env_overrides={"APP_TOKEN": "${HOST_SECRET}"},
        )

    runner = ComposeSandboxRunner()
    disallowed_setup = _make_compose_profile().model_copy(
        update={
            "network": NetworkPolicy(
                allow_egress_in_setup=True,
                allowed_setup_hosts=["registry.npmjs.org"],
            )
        }
    )
    with pytest.raises(SandboxSecurityError, match="cannot be enforced"):
        runner.check_setup_network_policy(disallowed_setup)


def test_load_repository_profile_hashes_trusted_compose_assets(tmp_path: Path) -> None:
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (profiles_dir / "compose-svc.yml").write_text(
        "services:\n  app:\n    image: " + PINNED_NODE + "\n", encoding="utf-8"
    )
    (profiles_dir / "compose-svc.env").write_text("NODE_ENV=test\n", encoding="utf-8")
    (profiles_dir / "compose-svc.yaml").write_text(
        f"""
schema_version: 1
repository_id: compose-svc
remote: https://gitlab.example.com/team/compose-svc.git
base_branch: main
runtime_image: {PINNED_NODE}
sandbox_mode: compose
checks:
  - name: unit
    argv: ["node", "--test"]
compose:
  compose_file: compose-svc.yml
  application_service: app
  env_template: compose-svc.env
""",
        encoding="utf-8",
    )
    prof, digest = load_repository_profile(profiles_dir, "compose-svc")
    assert prof.compose is not None
    assert prof.compose.compose_file_sha256 is not None
    assert prof.compose.env_template_sha256 is not None
    assert len(digest) == 64

    # Corrupting hash must fail closed.
    bad_yaml = (profiles_dir / "compose-svc.yaml").read_text(encoding="utf-8") + (
        f'  compose_file_sha256: "{"0" * 64}"\n'
    )
    (profiles_dir / "compose-svc.yaml").write_text(bad_yaml, encoding="utf-8")
    with pytest.raises(ConfigError, match="SHA-256 does not match"):
        load_repository_profile(profiles_dir, "compose-svc")


@pytest.mark.parametrize(
    "mutator",
    [
        lambda d: d.__setitem__("include", ["other.yml"]),
        lambda d: d.__setitem__("name", "global_fixed"),
        lambda d: d["services"]["app"].__setitem__("container_name", "fixed-app"),
        lambda d: d["services"]["app"].__setitem__("ports", ["8080:8080"]),
        lambda d: d["services"]["app"].__setitem__("privileged", True),
        lambda d: d["services"]["app"].__setitem__("network_mode", "host"),
        lambda d: d["services"]["app"].__setitem__("pid", "host"),
        lambda d: d["services"]["app"].__setitem__("ipc", "host"),
        lambda d: d["services"]["app"].__setitem__("devices", ["/dev/kmsg:/dev/kmsg"]),
        lambda d: d["services"]["app"].__setitem__("cap_add", ["NET_ADMIN"]),
        lambda d: d["services"]["app"].__setitem__("env_file", [".env.prod"]),
        lambda d: d["services"]["app"].__setitem__("extends", {"file": "base.yml", "service": "a"}),
        lambda d: d["services"]["app"].__setitem__("restart", "always"),
        lambda d: d["services"]["app"].__setitem__("user", "0:0"),
        lambda d: d["services"]["app"].__setitem__("image", "node:22-alpine"),
        lambda d: d["services"]["app"]["volumes"].append(
            "/var/run/docker.sock:/var/run/docker.sock"
        ),
        lambda d: d["services"]["app"]["volumes"].append("/etc:/host_etc:ro"),
        lambda d: d["services"]["app"].__setitem__("build", {"context": "../outside"}),
        lambda d: d["services"]["app"].__setitem__("build", {"context": ".", "network": "host"}),
        lambda d: d["networks"]["default"].__setitem__("external", True),
        lambda d: d["networks"]["default"].__setitem__("name", "shared-net"),
        lambda d: d["volumes"]["pgdata"].__setitem__("external", True),
        lambda d: d["volumes"]["pgdata"].__setitem__("name", "global-pgdata"),
    ],
)
def test_validate_source_compose_yaml_rejects_unsafe_constructs(
    tmp_path: Path, mutator: Any
) -> None:
    prof = _make_compose_profile()
    data = copy.deepcopy(_valid_source_compose())
    mutator(data)
    with pytest.raises(SandboxSecurityError):
        validate_source_compose_yaml(data, profile=prof, trusted_root=tmp_path)


def test_validate_resolved_compose_config_enforces_isolation(tmp_path: Path) -> None:
    prof = _make_compose_profile()
    ws = tmp_path / "ws"
    ws.mkdir()
    proj = derive_compose_project_name("run-1", generation=1, role="candidate")
    resolved_ok = {
        "name": proj,
        "services": {
            "app": {
                "image": PINNED_NODE,
                "pull_policy": "never",
                "volumes": [{"type": "bind", "source": str(ws), "target": "/workspace"}],
            }
        },
        "networks": {"default": {"internal": True, "external": False}},
        "volumes": {"pgdata": {"external": False}},
    }
    validate_resolved_compose_config(
        resolved_ok,
        expected_project=proj,
        allowed_workspace_dir=ws,
        profile=prof,
    )

    bad_net = copy.deepcopy(resolved_ok)
    bad_net["networks"]["default"]["internal"] = False
    with pytest.raises(SandboxSecurityError, match="internal=true"):
        validate_resolved_compose_config(
            bad_net, expected_project=proj, allowed_workspace_dir=ws, profile=prof
        )

    bad_mount = copy.deepcopy(resolved_ok)
    bad_mount["services"]["app"]["volumes"] = [
        {"type": "bind", "source": str(tmp_path / "sibling"), "target": "/workspace"}
    ]
    with pytest.raises(SandboxSecurityError, match="outside"):
        validate_resolved_compose_config(
            bad_mount, expected_project=proj, allowed_workspace_dir=ws, profile=prof
        )


def test_compose_protected_paths_blocked_in_candidate_diff_and_tools(tmp_path: Path) -> None:
    prof = _make_compose_profile().model_copy(update={"allowed_write_paths": ["**"]})
    cand = tmp_path / "cand"
    (cand / "prisma").mkdir(parents=True)
    (cand / "docker-compose.orrry.yml").write_text("edited", encoding="utf-8")

    violations = validate_candidate_diff(
        candidate_dir=cand,
        changed_files=["docker-compose.orrry.yml", "prisma/schema.prisma"],
        diff_text="diff",
        profile=prof,
        frozen_repro_path=None,
    )
    assert any("docker-compose.orrry.yml" in v for v in violations)
    assert any("prisma/schema.prisma" in v for v in violations)

    exec_ctx = GuardedToolExecutor(
        run_id="run-1",
        role="implement",
        stage="implement",
        baseline_dir=tmp_path,
        candidate_dir=cand,
        profile=prof,
        budget=RunBudgetEnforcer(BudgetConfig()),
        artifacts=ArtifactStore(tmp_path / "art"),
        runner=DockerSandboxRunner(container_uid_gid="1000:1000"),
    )
    toolkit = WorkspaceToolKit(exec_ctx)
    denied_msg = toolkit.apply_patch("docker-compose.orrry.yml", "old", "new")
    assert "POLICY_DENIED" in denied_msg and "prohibited" in denied_msg
