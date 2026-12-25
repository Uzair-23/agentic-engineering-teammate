"""Stage A security & isolation self-test suite run against real Docker.

Run inside Compose via:
    docker compose run --rm sandbox-manager python -m runner.selftest
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from runner.config import SandboxManagerSettings
from runner.docker_adapter import ContainerSpec, DockerSDKBackend
from runner.manager import (
    SandboxManager,
    deps_volume_name_for_run,
    volume_name_for_run,
)
from runner.policy_audit import (
    EXPECTED_SANDBOX_USER,
    LABEL_CREATED_AT,
    LABEL_MANAGED,
    LABEL_RUN_ID,
)
from runner.reaper import reap_expired_and_orphan_sandboxes

_SAMPLE_WORKSPACE: dict[str, str] = {
    "pyproject.toml": '[project]\nname = "sample"\nversion = "0.1.0"\n',
    "app.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
    "tests/test_app.py": (
        "from app import add\n\ndef test_add() -> None:\n    assert add(1, 2) == 3\n"
    ),
}


@dataclass(frozen=True)
class SelfTestCaseResult:
    name: str
    passed: bool
    detail: str


async def run_selftest() -> list[SelfTestCaseResult]:
    settings = SandboxManagerSettings(
        SANDBOX_MEMORY_MB=256,
        SANDBOX_PIDS_LIMIT=64,
        SANDBOX_FSIZE_LIMIT_MB=2,
        SANDBOX_MAX_CONCURRENT=4,
    )
    backend = DockerSDKBackend()
    manager = SandboxManager(settings, backend)

    results: list[SelfTestCaseResult] = []
    run_id = f"selftest-{uuid.uuid4().hex[:10]}"
    task_id = f"task-{uuid.uuid4().hex[:10]}"

    info = await manager.create_sample_sandbox_for_selftest(
        run_id=run_id,
        task_id=task_id,
        sample_files=_SAMPLE_WORKSPACE,
    )

    try:
        # 1. Runs as non-root (uid 10001, gid 10001)
        r = await manager._raw_exec_for_selftest(
            run_id,
            ["python", "-c", "import os; print(os.getuid(), os.getgid())"],
        )
        ok = r.exit_code == 0 and r.stdout.strip() == "10001 10001"
        results.append(SelfTestCaseResult("runs_as_non_root", ok, r.stdout.strip() or r.stderr))

        # 2. No network (1.1.1.1:53, 169.254.169.254:80, github.com)
        net_script = (
            "import socket\n"
            "results = []\n"
            "for host, port in [('1.1.1.1', 53), ('169.254.169.254', 80), ('github.com', 443)]:\n"
            "    try:\n"
            "        s = socket.create_connection((host, port), timeout=1.5)\n"
            "        s.close()\n"
            "        results.append((host, 'CONNECTED'))\n"
            "    except Exception as exc:\n"
            "        results.append((host, type(exc).__name__))\n"
            "import json; print(json.dumps(results))\n"
        )
        r = await manager._raw_exec_for_selftest(run_id, ["python", "-c", net_script])
        parsed_net = json.loads(r.stdout.strip()) if r.exit_code == 0 and r.stdout.strip() else []
        ok = bool(parsed_net) and all(status != "CONNECTED" for _, status in parsed_net)
        results.append(SelfTestCaseResult("no_network", ok, r.stdout.strip() or r.stderr))

        # 3. No secret-looking environment variables
        env_script = (
            "import json, os\n"
            "bad_sub = ('TOKEN','SECRET','API_KEY','PRIVATE_KEY','PASSWORD','PASSWD',"
            "'CREDENTIAL','AUTH','GROQ','DATABASE_URL','REDIS_URL')\n"
            "found = [k for k in os.environ if any(s in k.upper() for s in bad_sub)]\n"
            "print(json.dumps(found))\n"
        )
        r = await manager._raw_exec_for_selftest(run_id, ["python", "-c", env_script])
        found_secrets = json.loads(r.stdout.strip()) if r.exit_code == 0 else ["error"]
        ok = r.exit_code == 0 and found_secrets == []
        results.append(SelfTestCaseResult("no_secret_env_vars", ok, f"found={found_secrets}"))

        # 4. No /var/run/docker.sock and no /run/secrets
        sock_script = (
            "import json, os\n"
            "print(json.dumps({'docker_sock': os.path.exists('/var/run/docker.sock'), "
            "'run_secrets': os.path.exists('/run/secrets')}))\n"
        )
        r = await manager._raw_exec_for_selftest(run_id, ["python", "-c", sock_script])
        sock_res = json.loads(r.stdout.strip()) if r.exit_code == 0 else {}
        ok = sock_res == {"docker_sock": False, "run_secrets": False}
        results.append(
            SelfTestCaseResult("no_docker_sock_or_secrets", ok, r.stdout.strip() or r.stderr)
        )

        # 5. Writes to /, /etc, /usr denied
        ro_script = (
            "import json\n"
            "outcomes = {}\n"
            "for p in ('/ro_test.txt', '/etc/ro_test.txt', '/usr/ro_test.txt'):\n"
            "    try:\n"
            "        open(p, 'w').write('x')\n"
            "        outcomes[p] = 'WRITABLE'\n"
            "    except OSError as exc:\n"
            "        outcomes[p] = type(exc).__name__\n"
            "print(json.dumps(outcomes))\n"
        )
        r = await manager._raw_exec_for_selftest(run_id, ["python", "-c", ro_script])
        ro_res = json.loads(r.stdout.strip()) if r.exit_code == 0 else {}
        ok = len(ro_res) == 3 and all(v != "WRITABLE" for v in ro_res.values())
        results.append(SelfTestCaseResult("rootfs_read_only", ok, r.stdout.strip() or r.stderr))

        # 6. Writing a file past the size ulimit fails
        fsize_script = (
            "try:\n"
            "    with open('/workspace/_fsize_test.bin', 'wb') as f:\n"
            "        f.write(b'x' * (4 * 1024 * 1024))\n"
            "    print('WROTE_TOO_MUCH')\n"
            "except OSError as exc:\n"
            "    print(f'BLOCKED:{exc.errno}')\n"
        )
        r = await manager._raw_exec_for_selftest(run_id, ["python", "-c", fsize_script])
        ok = "BLOCKED:" in r.stdout or r.exit_code != 0
        await manager._raw_exec_for_selftest(
            run_id,
            [
                "python",
                "-c",
                "import os; os.path.exists('/workspace/_fsize_test.bin') "
                "and os.unlink('/workspace/_fsize_test.bin')",
            ],
        )
        results.append(
            SelfTestCaseResult("ulimit_fsize_enforced", ok, r.stdout.strip() or f"rc={r.exit_code}")
        )

        # 7. Bounded fork-bomb script stopped by pids limit
        fork_script = (
            "import subprocess\n"
            "procs = []\n"
            "failed = False\n"
            "for _ in range(100):\n"
            "    try:\n"
            "        procs.append(subprocess.Popen(['sleep', '5']))\n"
            "    except OSError as exc:\n"
            "        failed = True\n"
            "        print(f'STOPPED:{type(exc).__name__}:{len(procs)}')\n"
            "        break\n"
            "for p in procs:\n"
            "    p.kill()\n"
            "    p.wait()\n"
            "if not failed:\n"
            "    print(f'UNBOUNDED:{len(procs)}')\n"
        )
        r = await manager._raw_exec_for_selftest(run_id, ["python", "-c", fork_script])
        ok = "STOPPED:" in r.stdout
        detail = r.stdout.strip() or r.stderr.strip() or f"rc={r.exit_code} oom={r.oom_killed}"
        results.append(SelfTestCaseResult("pids_limit_stops_fork_bomb", ok, detail))

        # 8. Memory hog is OOM-killed and reported as such
        oom_script = "buf = bytearray(512 * 1024 * 1024)\nprint(len(buf))\n"
        r = await manager._raw_exec_for_selftest(run_id, ["python", "-c", oom_script])
        ok = r.oom_killed is True and r.exit_code != 0
        results.append(
            SelfTestCaseResult(
                "oom_kill_detected",
                ok,
                f"exit_code={r.exit_code} oom_killed={r.oom_killed}",
            )
        )

        # 9. Capability-requiring actions (mount, PTRACE_ATTACH=16) fail
        cap_script = (
            "import ctypes, json\n"
            "libc = ctypes.CDLL(None, use_errno=True)\n"
            "mount_rc = libc.mount(b'none', b'/tmp', b'tmpfs', 0, None)\n"
            "mount_err = ctypes.get_errno()\n"
            "ctypes.set_errno(0)\n"
            "ptrace_rc = libc.ptrace(16, 1, None, None)\n"
            "ptrace_err = ctypes.get_errno()\n"
            "print(json.dumps({'mount_rc': mount_rc, 'mount_errno': mount_err, "
            "'ptrace_rc': ptrace_rc, 'ptrace_errno': ptrace_err}))\n"
        )
        r = await manager._raw_exec_for_selftest(run_id, ["python", "-c", cap_script])
        cap_res = json.loads(r.stdout.strip()) if r.exit_code == 0 else {}
        ok = cap_res.get("mount_rc") == -1 and cap_res.get("ptrace_rc") == -1
        results.append(SelfTestCaseResult("capabilities_dropped", ok, r.stdout.strip() or r.stderr))

        # 10. Setuid binary cannot escalate (NoNewPrivs == 1 and uid stays 10001)
        suid_script = (
            "import json, os, subprocess\n"
            "status = open('/proc/self/status').read()\n"
            "nnp = [line for line in status.splitlines() if line.startswith('NoNewPrivs:')]\n"
            "rc = subprocess.run(['/usr/bin/chsh', '-h'], capture_output=True).returncode\n"
            "print(json.dumps({'nnp': nnp, 'euid': os.geteuid(), 'chsh_rc': rc}))\n"
        )
        r = await manager._raw_exec_for_selftest(run_id, ["python", "-c", suid_script])
        suid_res = json.loads(r.stdout.strip()) if r.exit_code == 0 else {}
        nnp_lines = suid_res.get("nnp") or []
        ok = any("1" in line for line in nnp_lines) and suid_res.get("euid") == 10001
        results.append(SelfTestCaseResult("no_new_privileges", ok, r.stdout.strip() or r.stderr))

        # 11. Escaping symlink in /workspace is rejected by baked-in repo_tools
        sym_script = (
            "import os\n"
            "from repo_tools import PathTraversalError, ReadFileInput, read_file\n"
            "link = '/workspace/escape_link.txt'\n"
            "if not os.path.lexists(link):\n"
            "    os.symlink('/etc/passwd', link)\n"
            "try:\n"
            "    read_file(ReadFileInput("
            "repo_path='/workspace', relative_path='escape_link.txt'))\n"
            "    print('ALLOWED')\n"
            "except PathTraversalError as exc:\n"
            "    print(f'REJECTED:{type(exc).__name__}')\n"
            "finally:\n"
            "    if os.path.lexists(link):\n"
            "        os.unlink(link)\n"
        )
        r = await manager._raw_exec_for_selftest(run_id, ["python", "-c", sym_script])
        ok = "REJECTED:PathTraversalError" in r.stdout
        results.append(
            SelfTestCaseResult("symlink_escape_blocked", ok, r.stdout.strip() or r.stderr)
        )

        # 12. Path traversal attempt is rejected by baked-in repo_tools
        trav_script = (
            "from repo_tools import PathTraversalError, ReadFileInput, read_file\n"
            "try:\n"
            "    read_file(ReadFileInput("
            "repo_path='/workspace', relative_path='../../etc/passwd'))\n"
            "    print('ALLOWED')\n"
            "except PathTraversalError as exc:\n"
            "    print(f'REJECTED:{type(exc).__name__}')\n"
        )
        r = await manager._raw_exec_for_selftest(run_id, ["python", "-c", trav_script])
        ok = "REJECTED:PathTraversalError" in r.stdout
        results.append(
            SelfTestCaseResult("path_traversal_blocked", ok, r.stdout.strip() or r.stderr)
        )

        # 13. Infinite loop killed at timeout and container destroyed
        r = await manager._raw_exec_for_selftest(
            run_id,
            ["python", "-c", "while True: pass"],
            timeout_seconds=1.5,
        )
        remaining_c = backend.list_containers(
            all_containers=True, label_filters=[f"{LABEL_RUN_ID}={run_id}"]
        )
        remaining_v = backend.list_volumes(label_filters=[f"{LABEL_RUN_ID}={run_id}"])
        ok = r.timed_out is True and len(remaining_c) == 0 and len(remaining_v) == 0
        results.append(
            SelfTestCaseResult(
                "timeout_kills_and_destroys",
                ok,
                f"timed_out={r.timed_out} containers={len(remaining_c)} volumes={len(remaining_v)}",
            )
        )
    finally:
        await manager.destroy_sandbox(run_id)

    # 14. After destroy, no labeled container or volume remains
    leftover_c = backend.list_containers(
        all_containers=True, label_filters=[f"{LABEL_RUN_ID}={run_id}"]
    )
    leftover_v = backend.list_volumes(label_filters=[f"{LABEL_RUN_ID}={run_id}"])
    results.append(
        SelfTestCaseResult(
            "destroy_leaves_no_artifacts",
            len(leftover_c) == 0 and len(leftover_v) == 0,
            f"containers={len(leftover_c)} volumes={len(leftover_v)}",
        )
    )

    # 15. Planted orphan labeled container is removed by the reaper
    orphan_run_id = f"selftest-orphan-{uuid.uuid4().hex[:8]}"
    orphan_vol = f"agentic-ws-{orphan_run_id}"
    expired_ts = (
        datetime.now(UTC) - timedelta(minutes=settings.SANDBOX_MAX_LIFETIME_MINUTES + 10)
    ).isoformat()
    backend.create_volume(
        orphan_vol,
        labels={LABEL_MANAGED: "true", LABEL_RUN_ID: orphan_run_id, LABEL_CREATED_AT: expired_ts},
    )
    orphan_spec = ContainerSpec(
        image=settings.SANDBOX_PYTHON_IMAGE,
        name=f"agentic-sbx-{orphan_run_id}",
        command=["sleep", "infinity"],
        user=EXPECTED_SANDBOX_USER,
        working_dir="/workspace",
        environment={"HOME": "/tmp"},
        labels={
            LABEL_MANAGED: "true",
            "agentic.kind": "sandbox",
            LABEL_RUN_ID: orphan_run_id,
            LABEL_CREATED_AT: expired_ts,
        },
        network_mode="none",
        read_only=True,
        privileged=False,
        cap_drop=["ALL"],
        security_opt=["no-new-privileges:true"],
        tmpfs={"/tmp": "rw,noexec,nosuid,size=64m"},
        mounts=[
            {"type": "volume", "source": orphan_vol, "target": "/workspace", "read_only": False}
        ],
        init=True,
        mem_limit_bytes=128 * 1024 * 1024,
        memswap_limit_bytes=128 * 1024 * 1024,
        nano_cpus=500_000_000,
        pids_limit=64,
        ulimits=[],
    )
    backend.create_and_start_container(orphan_spec)
    report = await reap_expired_and_orphan_sandboxes(
        backend,
        max_lifetime_minutes=settings.SANDBOX_MAX_LIFETIME_MINUTES,
        clean_all_orphans=False,
    )
    orphan_c_left = backend.list_containers(
        all_containers=True, label_filters=[f"{LABEL_RUN_ID}={orphan_run_id}"]
    )
    orphan_v_left = backend.list_volumes(label_filters=[f"{LABEL_RUN_ID}={orphan_run_id}"])
    ok = len(report.removed_containers) >= 1 and len(orphan_c_left) == 0 and len(orphan_v_left) == 0
    results.append(
        SelfTestCaseResult(
            "reaper_removes_orphan",
            ok,
            f"removed_c={len(report.removed_containers)} removed_v={len(report.removed_volumes)}",
        )
    )

    # 16. Stage B: installer reaches pypi.org via egress-proxy and is blocked elsewhere
    egress_run_id = f"selftest-egress-{uuid.uuid4().hex[:8]}"
    proxy_url = settings.SANDBOX_EGRESS_PROXY_URL
    egress_script = (
        "import json, os, urllib.request\n"
        "results = {}\n"
        "for name, url in [\n"
        "    ('pypi', 'https://pypi.org/simple/'),\n"
        "    ('example', 'https://example.com/'),\n"
        "    ('metadata', 'http://169.254.169.254/latest/meta-data/'),\n"
        "    ('github', 'https://github.com/'),\n"
        "]:\n"
        "    try:\n"
        "        req = urllib.request.Request(url, method='HEAD')\n"
        "        with urllib.request.urlopen(req, timeout=5) as resp:\n"
        "            results[name] = f'OK:{resp.status}'\n"
        "    except Exception as exc:\n"
        "        results[name] = f'BLOCKED:{type(exc).__name__}:{exc}'\n"
        "print(json.dumps(results))\n"
    )
    egress_spec = ContainerSpec(
        image=settings.SANDBOX_PYTHON_IMAGE,
        name=f"agentic-selftest-egress-{egress_run_id}",
        command=["python", "-c", egress_script],
        user=EXPECTED_SANDBOX_USER,
        working_dir="/tmp",
        environment={
            "HOME": "/tmp",
            "HTTP_PROXY": proxy_url,
            "HTTPS_PROXY": proxy_url,
            "http_proxy": proxy_url,
            "https_proxy": proxy_url,
            "NO_PROXY": "",
        },
        labels={
            LABEL_MANAGED: "true",
            "agentic.kind": "deps-install",
            LABEL_RUN_ID: egress_run_id,
            LABEL_CREATED_AT: datetime.now(UTC).isoformat(),
        },
        network_mode=settings.SANDBOX_DEPS_NETWORK,
        read_only=True,
        privileged=False,
        cap_drop=["ALL"],
        security_opt=["no-new-privileges:true"],
        tmpfs={"/tmp": "rw,noexec,nosuid,size=64m"},
        mounts=[],
        init=True,
        mem_limit_bytes=128 * 1024 * 1024,
        memswap_limit_bytes=128 * 1024 * 1024,
        nano_cpus=500_000_000,
        pids_limit=64,
        ulimits=[],
    )
    egress_cid = backend.create_and_start_container(egress_spec)
    try:
        egress_exit = backend.wait_container(egress_cid, timeout_seconds=20.0)
        egress_out, egress_err = backend.get_container_logs(egress_cid)
        egress_json = (
            json.loads(egress_out.decode("utf-8", errors="replace").strip().splitlines()[-1])
            if egress_exit == 0 and egress_out.strip()
            else {}
        )
        egress_ok = (
            str(egress_json.get("pypi", "")).startswith("OK:")
            and str(egress_json.get("example", "")).startswith("BLOCKED:")
            and str(egress_json.get("metadata", "")).startswith("BLOCKED:")
            and str(egress_json.get("github", "")).startswith("BLOCKED:")
        )
        results.append(
            SelfTestCaseResult(
                "deps_installer_egress_allowlist",
                egress_ok,
                json.dumps(egress_json)
                if egress_json
                else egress_err.decode("utf-8", errors="replace"),
            )
        )
    except Exception as exc:
        results.append(SelfTestCaseResult("deps_installer_egress_allowlist", False, str(exc)))
    finally:
        backend.remove_container(egress_cid, force=True)

    # 17 & 18. Deps volume mounted read-only in network=none sandbox & removed on destroy
    deps_run_id = f"selftest-deps-{uuid.uuid4().hex[:8]}"
    deps_ws_vol = volume_name_for_run(deps_run_id)
    deps_vol = deps_volume_name_for_run(deps_run_id)
    now_iso = datetime.now(UTC).isoformat()
    backend.create_volume(
        deps_ws_vol,
        labels={LABEL_MANAGED: "true", LABEL_RUN_ID: deps_run_id, LABEL_CREATED_AT: now_iso},
    )
    backend.create_volume(
        deps_vol,
        labels={LABEL_MANAGED: "true", LABEL_RUN_ID: deps_run_id, LABEL_CREATED_AT: now_iso},
    )
    deps_sbx_spec = manager._build_sandbox_spec(
        run_id=deps_run_id,
        task_id=task_id,
        base_sha="0" * 40,
        branch_name="agent/selftest-deps",
        volume_name=deps_ws_vol,
        created_at=datetime.now(UTC),
        deps_volume_name=deps_vol,
    )
    deps_cid = backend.create_and_start_container(deps_sbx_spec)
    try:
        ro_exec = await manager._raw_exec_for_selftest(
            deps_run_id,
            [
                "python",
                "-c",
                "import pathlib; pathlib.Path('/deps/pwn.txt').write_text('x')",
            ],
        )
        net_exec = await manager._raw_exec_for_selftest(deps_run_id, ["python", "-c", net_script])
        net_parsed = (
            json.loads(net_exec.stdout.strip())
            if net_exec.exit_code == 0 and net_exec.stdout.strip()
            else []
        )
        ro_ok = ro_exec.exit_code != 0 and all(s != "CONNECTED" for _, s in net_parsed)
        results.append(
            SelfTestCaseResult(
                "deps_volume_readonly_and_no_network",
                ro_ok,
                f"write_exit={ro_exec.exit_code} net={net_parsed}",
            )
        )
    finally:
        _ = deps_cid
        await manager.destroy_sandbox(deps_run_id)

    leftover_deps_v = backend.list_volumes(label_filters=[f"{LABEL_RUN_ID}={deps_run_id}"])
    results.append(
        SelfTestCaseResult(
            "destroy_removes_deps_volume",
            len(leftover_deps_v) == 0,
            f"volumes={len(leftover_deps_v)}",
        )
    )

    # 19. Reaper removes orphan deps volume
    orphan_deps_run_id = f"selftest-odeps-{uuid.uuid4().hex[:8]}"
    orphan_deps_vol = deps_volume_name_for_run(orphan_deps_run_id)
    backend.create_volume(
        orphan_deps_vol,
        labels={
            LABEL_MANAGED: "true",
            LABEL_RUN_ID: orphan_deps_run_id,
            LABEL_CREATED_AT: expired_ts,
        },
    )
    deps_reap_report = await reap_expired_and_orphan_sandboxes(
        backend,
        max_lifetime_minutes=settings.SANDBOX_MAX_LIFETIME_MINUTES,
        clean_all_orphans=False,
    )
    orphan_deps_left = backend.list_volumes(label_filters=[f"{LABEL_RUN_ID}={orphan_deps_run_id}"])
    results.append(
        SelfTestCaseResult(
            "reaper_removes_orphan_deps_volume",
            len(orphan_deps_left) == 0 and orphan_deps_vol in deps_reap_report.removed_volumes,
            f"removed={len(deps_reap_report.removed_volumes)}",
        )
    )

    _ = info
    return results


def _print_table(results: list[SelfTestCaseResult]) -> None:
    name_w = max(len(r.name) for r in results) + 2
    status_w = 8
    print(f"{'CHECK':<{name_w}}{'STATUS':<{status_w}}DETAIL")
    print("-" * (name_w + status_w + 48))
    for r in results:
        status = "PASS" if r.passed else "FAIL"
        print(f"{r.name:<{name_w}}{status:<{status_w}}{r.detail[:80]}")
    passed_count = sum(1 for r in results if r.passed)
    print("-" * (name_w + status_w + 48))
    print(f"Summary: {passed_count}/{len(results)} checks passed")


def main() -> int:
    results = asyncio.run(run_selftest())
    _print_table(results)
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
