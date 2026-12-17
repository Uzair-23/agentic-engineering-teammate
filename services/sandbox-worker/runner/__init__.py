"""Sandbox lifecycle, policy audit, and execution runner package."""

from runner.config import SandboxManagerSettings, load_sandbox_settings
from runner.docker_adapter import ContainerSpec, DockerBackend, DockerSDKBackend, ExecOutput
from runner.exceptions import (
    SandboxCheckoutError,
    SandboxCommandPolicyError,
    SandboxConcurrencyLimitError,
    SandboxConfigurationError,
    SandboxConflictError,
    SandboxEditError,
    SandboxError,
    SandboxNotFoundError,
    SandboxOOMError,
    SandboxPolicyViolationError,
    SandboxTimeoutError,
    SandboxToolError,
    SandboxValidationError,
    SandboxWorkspaceLimitError,
)
from runner.manager import RawExecResult, SandboxInfo, SandboxManager
from runner.policy_audit import audit_container_policy, is_secret_env_name
from runner.reaper import (
    ReaperReport,
    SandboxReaperLoop,
    reap_expired_and_orphan_sandboxes,
    reap_expired_and_orphan_sandboxes_sync,
)

__all__ = [
    "ContainerSpec",
    "DockerBackend",
    "DockerSDKBackend",
    "ExecOutput",
    "RawExecResult",
    "ReaperReport",
    "SandboxCheckoutError",
    "SandboxCommandPolicyError",
    "SandboxConcurrencyLimitError",
    "SandboxConfigurationError",
    "SandboxConflictError",
    "SandboxEditError",
    "SandboxError",
    "SandboxInfo",
    "SandboxManager",
    "SandboxManagerSettings",
    "SandboxNotFoundError",
    "SandboxOOMError",
    "SandboxPolicyViolationError",
    "SandboxReaperLoop",
    "SandboxTimeoutError",
    "SandboxToolError",
    "SandboxValidationError",
    "SandboxWorkspaceLimitError",
    "audit_container_policy",
    "is_secret_env_name",
    "load_sandbox_settings",
    "reap_expired_and_orphan_sandboxes",
    "reap_expired_and_orphan_sandboxes_sync",
]
