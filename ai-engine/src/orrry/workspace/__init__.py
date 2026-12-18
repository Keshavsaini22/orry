"""Isolated Git snapshots, hardened Docker sandboxing, and trusted candidate verification."""

from orrry.workspace.candidate_verifier import (
    VerificationOutcome,
    validate_candidate_diff,
    verify_candidate_patch_and_checks,
)
from orrry.workspace.compose_runner import (
    ComposeOwnershipRecord,
    ComposeSandboxRunner,
    PreparedComposeStack,
    derive_compose_project_name,
    validate_resolved_compose_config,
    validate_source_compose_yaml,
)
from orrry.workspace.docker_runner import (
    BLOCKED_CONTAINER_ENV_KEYS,
    PINNED_IMAGE_DIGEST_RE,
    SAFE_CONTAINER_ENV_KEY_RE,
    CommandOutput,
    DockerSandboxRunner,
    truncate_and_redact_output,
)
from orrry.workspace.errors import SandboxError, SandboxSecurityError
from orrry.workspace.git_snapshot import (
    PinnedSnapshot,
    clone_and_pin_snapshot,
    compute_git_diff,
    copy_snapshot_to_writable_workspace,
    remove_tree_force,
)

__all__ = [
    "BLOCKED_CONTAINER_ENV_KEYS",
    "CommandOutput",
    "ComposeOwnershipRecord",
    "ComposeSandboxRunner",
    "DockerSandboxRunner",
    "PINNED_IMAGE_DIGEST_RE",
    "PinnedSnapshot",
    "PreparedComposeStack",
    "SAFE_CONTAINER_ENV_KEY_RE",
    "SandboxError",
    "SandboxSecurityError",
    "VerificationOutcome",
    "clone_and_pin_snapshot",
    "compute_git_diff",
    "copy_snapshot_to_writable_workspace",
    "derive_compose_project_name",
    "remove_tree_force",
    "truncate_and_redact_output",
    "validate_candidate_diff",
    "validate_resolved_compose_config",
    "validate_source_compose_yaml",
    "verify_candidate_patch_and_checks",
]
