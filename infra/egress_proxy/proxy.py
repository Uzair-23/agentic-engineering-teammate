"""Minimal, dependency-free CONNECT-only egress proxy for PyPI dependency installation.

Allows ONLY `CONNECT pypi.org:443` and `CONNECT files.pythonhosted.org:443`.
Denies all other HTTP methods, hosts, ports, and IP literals (including metadata endpoints).
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys

ALLOWED_HOSTS: frozenset[str] = frozenset({"pypi.org", "files.pythonhosted.org"})
ALLOWED_PORT = 443
MAX_HEADER_BYTES = 8192
CONNECT_TIMEOUT_SECONDS = 15.0

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s egress_proxy %(message)s",
    stream=sys.stdout,
)
_LOGGER = logging.getLogger("egress_proxy")


def is_allowed_connect_target(target: str) -> tuple[str, int] | None:
    """Validate `host:port` for CONNECT against the strict PyPI allowlist."""
    host, sep, port_str = target.strip().rpartition(":")
    if not sep or not host or not port_str.isdigit():
        return None
    port = int(port_str)
    clean_host = host.strip("[]").lower().rstrip(".")
    if port != ALLOWED_PORT or clean_host not in ALLOWED_HOSTS:
        return None
    return clean_host, port


async def _relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError, OSError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def handle_client(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
) -> None:
    """Handle a single proxy connection, permitting only allowlisted CONNECT tunnels."""
    upstream_writer: asyncio.StreamWriter | None = None
    try:
        raw_head = await asyncio.wait_for(
            client_reader.readuntil(b"\r\n\r\n"),
            timeout=10.0,
        )
        if len(raw_head) > MAX_HEADER_BYTES:
            client_writer.write(b"HTTP/1.1 431 Request Header Fields Too Large\r\n\r\n")
            await client_writer.drain()
            return
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, ConnectionError):
        try:
            client_writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
            await client_writer.drain()
        except Exception:
            pass
        client_writer.close()
        return

    first_line = raw_head.split(b"\r\n", 1)[0].decode("latin-1", errors="replace").strip()
    parts = first_line.split()
    if len(parts) != 3:
        client_writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        await client_writer.drain()
        client_writer.close()
        return

    method, target, _version = parts
    if method.upper() != "CONNECT":
        _LOGGER.warning("denied_method method=%s target=%s", method, target)
        client_writer.write(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
        await client_writer.drain()
        client_writer.close()
        return

    parsed = is_allowed_connect_target(target)
    if parsed is None:
        _LOGGER.warning("denied_target target=%s", target)
        client_writer.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
        await client_writer.drain()
        client_writer.close()
        return

    host, port = parsed
    try:
        upstream_reader, upstream_writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=CONNECT_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        _LOGGER.warning("upstream_connect_failed host=%s err=%s", host, type(exc).__name__)
        client_writer.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
        await client_writer.drain()
        client_writer.close()
        return

    _LOGGER.info("allowed_connect host=%s port=%d", host, port)
    client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
    await client_writer.drain()

    await asyncio.gather(
        _relay(client_reader, upstream_writer),
        _relay(upstream_reader, client_writer),
        return_exceptions=True,
    )


async def main() -> None:
    port = int(os.environ.get("EGRESS_PROXY_PORT", "3128"))
    server = await asyncio.start_server(handle_client, "0.0.0.0", port)
    _LOGGER.info("listening host=0.0.0.0 port=%d allowlist=%s", port, sorted(ALLOWED_HOSTS))
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
