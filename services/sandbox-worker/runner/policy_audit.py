from __future__ import annotations

from typing import Any

from runner.exceptions import SandboxPolicyViolationError

LABEL_MANAGED = "agentic.managed"
LABEL_RUN_ID = "agentic.run_id"
LABEL_TASK_ID = "agentic.task_id"
LABEL_CREATED_AT = "agentic.created_at"
LABEL_BASE_SHA = "agentic.base_sha"
LABEL_BRANCH = "agentic.branch"

EXPECTED_SANDBOX_USER = "10001:10001"

_SECRET_ENV_SUBSTRINGS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "API_KEY",
    "PRIVATE_KEY",
    "CREDENTIAL",
    "AUTH",
    "DATABASE_URL",
    "REDIS_URL",
    "GROQ",
    "GITHUB_APP",
)


def is_secret_env_name(name: str) -> bool:
    """Return True if an environment variable name looks like a secret or credential."""
    upper = name.upper()
    return any(sub in upper for sub in _SECRET_ENV_SUBSTRINGS)


def audit_container_policy(
    container_attrs: dict[str, Any],
    *,
    expected_volume_name: str,
    expected_run_id: str,
    expected_image: str | None = None,
) -> list[str]:
    """Inspect a container's Docker attributes and enforce all sandbox security invariants.

    Raises `SandboxPolicyViolationError` if any invariant is violated.
    Returns an empty list on pass (or raises with all detected violations).
    """
    violations: list[str] = []
    config = container_attrs.get("Config") or {}
    host_config = container_attrs.get("HostConfig") or {}
    mounts = container_attrs.get("Mounts")
    if mounts is None:
        mounts = []

    if expected_image is not None and config.get("Image") != expected_image:
        violations.append(
            f"Image mismatch: expected {expected_image!r}, got {config.get('Image')!r}"
        )

    user = config.get("User")
    if user != EXPECTED_SANDBOX_USER:
        violations.append(f"Container user must be {EXPECTED_SANDBOX_USER!r}, got {user!r}")

    if host_config.get("Privileged") is not False:
        violations.append("Privileged mode must be disabled (Privileged=False)")

    if host_config.get("NetworkMode") != "none":
        violations.append(f"NetworkMode must be 'none', got {host_config.get('NetworkMode')!r}")

    cap_drop = [str(c).upper() for c in (host_config.get("CapDrop") or [])]
    if "ALL" not in cap_drop:
        violations.append(f"CapDrop must include 'ALL', got {host_config.get('CapDrop')!r}")

    cap_add = host_config.get("CapAdd") or []
    if cap_add:
        violations.append(f"CapAdd must be empty, got {cap_add!r}")

    security_opt = [str(opt).lower() for opt in (host_config.get("SecurityOpt") or [])]
    if not any(opt in {"no-new-privileges", "no-new-privileges:true"} for opt in security_opt):
        violations.append("SecurityOpt must include 'no-new-privileges:true'")
    if any("seccomp" in opt and "unconfined" in opt for opt in security_opt):
        violations.append("Default seccomp profile must not be disabled (unconfined)")

    if host_config.get("ReadonlyRootfs") is not True:
        violations.append("ReadonlyRootfs must be True")

    if host_config.get("Devices"):
        violations.append(f"Devices must be empty, got {host_config.get('Devices')!r}")

    if host_config.get("Binds"):
        violations.append(f"Host bind mounts are forbidden, got {host_config.get('Binds')!r}")

    if host_config.get("Init") is not True:
        violations.append("Init process must be enabled (Init=True)")

    memory = host_config.get("Memory") or 0
    memory_swap = host_config.get("MemorySwap")
    if not isinstance(memory, int) or memory <= 0:
        violations.append(f"Memory limit must be > 0, got {memory!r}")
    elif memory_swap != memory:
        violations.append(
            f"Swap must be disabled (MemorySwap == Memory == {memory}), got {memory_swap!r}"
        )

    nano_cpus = host_config.get("NanoCpus") or 0
    if not isinstance(nano_cpus, int) or nano_cpus <= 0:
        violations.append(f"NanoCpus limit must be > 0, got {nano_cpus!r}")

    pids_limit = host_config.get("PidsLimit") or 0
    if not isinstance(pids_limit, int) or pids_limit <= 0:
        violations.append(f"PidsLimit must be > 0, got {pids_limit!r}")

    ulimits_raw = host_config.get("Ulimits") or []
    ulimit_map: dict[str, dict[str, Any]] = {
        str(item.get("Name", "")).lower(): item for item in ulimits_raw if isinstance(item, dict)
    }
    for required_ulimit in ("nofile", "nproc", "fsize"):
        entry = ulimit_map.get(required_ulimit)
        if not entry or (entry.get("Soft") or 0) <= 0 or (entry.get("Hard") or 0) <= 0:
            violations.append(f"Missing or non-positive ulimit {required_ulimit!r}")

    tmpfs = host_config.get("Tmpfs") or {}
    tmp_opts = str(tmpfs.get("/tmp", "")).lower()
    if "/tmp" not in tmpfs:
        violations.append("Tmpfs mount for /tmp is required")
    else:
        for required_opt in ("noexec", "nosuid", "size="):
            if required_opt not in tmp_opts:
                violations.append(f"/tmp tmpfs missing required option {required_opt!r}")

    if not isinstance(mounts, list) or len(mounts) != 1:
        violations.append(f"Expected exactly 1 mount (/workspace volume), got {mounts!r}")
    else:
        mount = mounts[0]
        if not isinstance(mount, dict):
            violations.append("Invalid mount inspection payload")
        else:
            if mount.get("Type") != "volume":
                violations.append(f"Mount type must be 'volume', got {mount.get('Type')!r}")
            if mount.get("Name") != expected_volume_name:
                violations.append(
                    f"Mount volume mismatch: expected {expected_volume_name!r}, "
                    f"got {mount.get('Name')!r}"
                )
            if mount.get("Destination") != "/workspace":
                violations.append(
                    f"Mount destination must be '/workspace', got {mount.get('Destination')!r}"
                )
            if mount.get("RW") is not True:
                violations.append("Workspace volume mount must be writable")
            for forbidden in ("/var/run/docker.sock", "docker.sock", "/run/secrets"):
                src = str(mount.get("Source") or "")
                dst = str(mount.get("Destination") or "")
                if forbidden in src or forbidden in dst:
                    violations.append(f"Forbidden mount detected: {forbidden}")

    env_list = config.get("Env") or []
    for raw_entry in env_list:
        key = str(raw_entry).split("=", 1)[0]
        if is_secret_env_name(key):
            violations.append(f"Secret-looking environment variable is forbidden: {key!r}")

    labels = config.get("Labels") or {}
    if labels.get(LABEL_MANAGED) != "true":
        violations.append(f"Missing required label {LABEL_MANAGED}=true")
    if labels.get(LABEL_RUN_ID) != expected_run_id:
        violations.append(f"Label {LABEL_RUN_ID} mismatch: got {labels.get(LABEL_RUN_ID)!r}")
    if not labels.get(LABEL_CREATED_AT):
        violations.append(f"Missing required label {LABEL_CREATED_AT}")

    if violations:
        raise SandboxPolicyViolationError(
            "Sandbox container failed security policy audit:\n- " + "\n- ".join(violations)
        )
    return violations
