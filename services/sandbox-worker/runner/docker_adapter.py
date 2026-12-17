from __future__ import annotations

import contextlib
import struct
from dataclasses import dataclass
from typing import Any, Protocol

import docker
from docker.errors import APIError, NotFound
from docker.types import Mount, Ulimit


@dataclass(frozen=True)
class ExecOutput:
    """Raw output from running a command inside a Docker container."""

    exit_code: int
    stdout: bytes
    stderr: bytes


@dataclass(frozen=True)
class ContainerSpec:
    """Declarative specification for creating a Docker container."""

    image: str
    name: str
    command: list[str]
    user: str
    working_dir: str
    environment: dict[str, str]
    labels: dict[str, str]
    network_mode: str
    read_only: bool
    privileged: bool
    cap_drop: list[str]
    security_opt: list[str]
    tmpfs: dict[str, str]
    mounts: list[dict[str, Any]]
    init: bool
    mem_limit_bytes: int
    memswap_limit_bytes: int
    nano_cpus: int
    pids_limit: int
    ulimits: list[dict[str, int | str]]


class DockerBackend(Protocol):
    """Minimal Docker Engine interface used by SandboxManager and Reaper."""

    def ping(self) -> bool: ...

    def create_volume(self, name: str, *, labels: dict[str, str]) -> dict[str, Any]: ...

    def remove_volume(self, name: str, *, force: bool = True) -> None: ...

    def list_volumes(self, *, label_filters: list[str] | None = None) -> list[dict[str, Any]]: ...

    def create_and_start_container(self, spec: ContainerSpec) -> str: ...

    def wait_container(self, container_id: str, *, timeout_seconds: float) -> int: ...

    def get_container_logs(
        self, container_id: str, *, stdout: bool = True, stderr: bool = True
    ) -> tuple[bytes, bytes]: ...

    def inspect_container(self, container_id: str) -> dict[str, Any]: ...

    def remove_container(self, container_id: str, *, force: bool = True) -> None: ...

    def list_containers(
        self, *, all_containers: bool = True, label_filters: list[str] | None = None
    ) -> list[dict[str, Any]]: ...

    def exec_in_container(
        self,
        container_id: str,
        cmd: list[str],
        *,
        user: str,
        workdir: str = "/workspace",
        stdin_data: bytes | None = None,
    ) -> ExecOutput: ...

    def container_stats(self, container_id: str) -> dict[str, Any]: ...


def _demux_docker_stream(raw: bytes) -> tuple[bytes, bytes]:
    """Decode Docker multiplexed exec/log stream frames into (stdout, stderr)."""
    if not raw:
        return b"", b""
    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    offset = 0
    total = len(raw)
    while offset + 8 <= total:
        stream_type = raw[offset]
        frame_len = struct.unpack(">I", raw[offset + 4 : offset + 8])[0]
        if stream_type not in (1, 2) or raw[offset + 1 : offset + 4] != b"\x00\x00\x00":
            # Not a multiplexed stream (fallback to stdout).
            return raw, b""
        end = offset + 8 + frame_len
        if end > total:
            return raw, b""
        payload = raw[offset + 8 : end]
        if stream_type == 1:
            stdout_chunks.append(payload)
        else:
            stderr_chunks.append(payload)
        offset = end
    if offset == 0:
        return raw, b""
    return b"".join(stdout_chunks), b"".join(stderr_chunks)


class DockerSDKBackend:
    """Docker Engine SDK implementation talking over the local Docker socket."""

    def __init__(self, client: docker.DockerClient | None = None) -> None:
        self._client = client if client is not None else docker.from_env()

    def ping(self) -> bool:
        return bool(self._client.ping())

    def create_volume(self, name: str, *, labels: dict[str, str]) -> dict[str, Any]:
        vol = self._client.volumes.create(name=name, labels=labels)
        return dict(vol.attrs)

    def remove_volume(self, name: str, *, force: bool = True) -> None:
        try:
            vol = self._client.volumes.get(name)
            vol.remove(force=force)
        except NotFound:
            return

    def list_volumes(self, *, label_filters: list[str] | None = None) -> list[dict[str, Any]]:
        filters: dict[str, Any] = {}
        if label_filters:
            filters["label"] = label_filters
        volumes = self._client.volumes.list(filters=filters)
        return [dict(v.attrs) for v in volumes]

    def create_and_start_container(self, spec: ContainerSpec) -> str:
        mounts = [
            Mount(
                target=str(m["target"]),
                source=str(m["source"]),
                type=str(m.get("type", "volume")),
                read_only=bool(m.get("read_only", False)),
            )
            for m in spec.mounts
        ]
        ulimits = [
            Ulimit(
                name=str(u["name"]),
                soft=int(u["soft"]),
                hard=int(u["hard"]),
            )
            for u in spec.ulimits
        ]
        container = self._client.containers.create(
            image=spec.image,
            name=spec.name,
            command=spec.command,
            user=spec.user,
            working_dir=spec.working_dir,
            environment=spec.environment,
            labels=spec.labels,
            network_mode=spec.network_mode,
            read_only=spec.read_only,
            privileged=spec.privileged,
            cap_drop=spec.cap_drop,
            security_opt=spec.security_opt,
            tmpfs=spec.tmpfs,
            mounts=mounts,
            init=spec.init,
            mem_limit=spec.mem_limit_bytes,
            memswap_limit=spec.memswap_limit_bytes,
            nano_cpus=spec.nano_cpus,
            pids_limit=spec.pids_limit,
            ulimits=ulimits,
            detach=True,
        )
        container.start()
        return str(container.id)

    def wait_container(self, container_id: str, *, timeout_seconds: float) -> int:
        container = self._client.containers.get(container_id)
        result = container.wait(timeout=timeout_seconds)
        return int(result.get("StatusCode", 1))

    def get_container_logs(
        self, container_id: str, *, stdout: bool = True, stderr: bool = True
    ) -> tuple[bytes, bytes]:
        container = self._client.containers.get(container_id)
        out_bytes = container.logs(stdout=stdout, stderr=False) if stdout else b""
        err_bytes = container.logs(stdout=False, stderr=stderr) if stderr else b""
        return bytes(out_bytes), bytes(err_bytes)

    def inspect_container(self, container_id: str) -> dict[str, Any]:
        raw = self._client.api.inspect_container(container_id)
        return dict(raw)

    def remove_container(self, container_id: str, *, force: bool = True) -> None:
        try:
            container = self._client.containers.get(container_id)
            container.remove(force=force, v=False)
        except NotFound:
            return
        except APIError as exc:
            if exc.status_code == 404:
                return
            raise

    def list_containers(
        self, *, all_containers: bool = True, label_filters: list[str] | None = None
    ) -> list[dict[str, Any]]:
        filters: dict[str, Any] = {}
        if label_filters:
            filters["label"] = label_filters
        containers = self._client.containers.list(all=all_containers, filters=filters)
        return [self.inspect_container(str(c.id)) for c in containers]

    def exec_in_container(
        self,
        container_id: str,
        cmd: list[str],
        *,
        user: str,
        workdir: str = "/workspace",
        stdin_data: bytes | None = None,
    ) -> ExecOutput:
        api = self._client.api
        if stdin_data is None:
            exec_info = api.exec_create(
                container_id,
                cmd,
                stdout=True,
                stderr=True,
                stdin=False,
                user=user,
                workdir=workdir,
            )
            raw = api.exec_start(exec_info["Id"], detach=False, demux=True)
            stdout_bytes = bytes(raw[0] or b"") if isinstance(raw, tuple) else bytes(raw or b"")
            stderr_bytes = bytes(raw[1] or b"") if isinstance(raw, tuple) else b""
        else:
            exec_info = api.exec_create(
                container_id,
                cmd,
                stdout=True,
                stderr=True,
                stdin=True,
                user=user,
                workdir=workdir,
            )
            sock = api.exec_start(exec_info["Id"], socket=True, demux=False)
            try:
                raw_sock = getattr(sock, "_sock", sock)
                raw_sock.sendall(stdin_data)
                if hasattr(raw_sock, "shutdown") and type(raw_sock).__name__ != "NpipeSocket":
                    with contextlib.suppress(OSError):
                        raw_sock.shutdown(1)  # SHUT_WR
                chunks: list[bytes] = []
                while True:
                    try:
                        chunk = raw_sock.recv(65536)
                    except Exception as exc:
                        if getattr(exc, "winerror", None) == 109 or (
                            exc.args and exc.args[0] == 109
                        ):
                            break
                        raise
                    if not chunk:
                        break
                    chunks.append(chunk)
            finally:
                sock.close()
            stdout_bytes, stderr_bytes = _demux_docker_stream(b"".join(chunks))

        exec_inspect = api.exec_inspect(exec_info["Id"])
        exit_code = int(exec_inspect.get("ExitCode", 1))
        return ExecOutput(exit_code=exit_code, stdout=stdout_bytes, stderr=stderr_bytes)

    def container_stats(self, container_id: str) -> dict[str, Any]:
        container = self._client.containers.get(container_id)
        return dict(container.stats(stream=False))
