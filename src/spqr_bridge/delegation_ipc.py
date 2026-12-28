"""Private per-job Unix IPC and its stdio MCP entry point."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import socket
import stat
import struct
import sys
from typing import Awaitable, Callable

from .envpolicy import JOB_TOKEN as TOKEN_ENV
from .forward import (MAX_LINE_BYTES, MAX_RESPONSE_BYTES, REQUEST_TIMEOUT, TOOLS,
                      ForwardError, Forwarder, build_forward_server)

MAX_CONNECTIONS = 8
JobHandler = Callable[[str, str, dict], Awaitable[dict]]


def _error(code: str, message: str) -> dict:
    return {"ok": False, "error": {"code": code, "message": message}}


async def _dispatch(request: object, callback: JobHandler) -> dict:
    if not isinstance(request, dict):
        return _error("invalid_request", "invalid request")
    token, tool, args = (request.get(key) for key in ("token", "tool", "arguments"))
    fields = {"token", "tool", "arguments"}
    if tool != "hello":
        fields.add("principal_id")
    if (set(request) != fields or not isinstance(token, str) or not token or len(token) > 4096
            or not token.isascii() or not isinstance(tool, str) or not isinstance(args, dict)):
        return _error("invalid_request", "invalid request")
    if tool != "hello" and request["principal_id"] != "job":
        return _error("unauthenticated", "authentication required")
    if tool not in TOOLS and tool not in {"hello", "check"}:
        return _error("unknown_tool", "unknown bridge tool")
    if tool in {"hello", "check", "list_agents"} and args:
        return _error("invalid_arguments", "invalid tool arguments")
    return await callback(token, tool, args)


class JobEndpoint:
    def __init__(self, path: Path, callback: JobHandler):
        self.path = path
        self.callback = callback
        self.server: asyncio.AbstractServer
        self.identity: tuple[int, int]
        self.connections: set[asyncio.Task] = set()

    def accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if not self.server.is_serving() or len(self.connections) >= MAX_CONNECTIONS:
            writer.close()
            return
        task = asyncio.create_task(self.handle(reader, writer))
        self.connections.add(task)
        task.add_done_callback(self.connections.discard)
        task.add_done_callback(lambda finished: writer.transport.abort() if finished.cancelled() else None)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            peer = writer.get_extra_info("socket")
            _, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != os.getuid():
                return
            async with asyncio.timeout(REQUEST_TIMEOUT):
                try:
                    line = await reader.readline()
                    if len(line) > MAX_LINE_BYTES or not line.endswith(b"\n"):
                        raise ValueError
                    request = json.loads(line)
                except (ValueError, RecursionError):
                    result = _error("invalid_request", "invalid or oversized request")
                else:
                    try:
                        result = await _dispatch(request, self.callback)
                    except Exception:
                        result = _error("internal_error", "bridge request failed")
                wire = json.dumps(result, ensure_ascii=True).encode() + b"\n"
                if len(wire) > MAX_RESPONSE_BYTES:
                    error = _error("response_too_large", "result exceeds the IPC frame limit")
                    wire = json.dumps(error).encode() + b"\n"
                writer.write(wire)
                await writer.drain()
        except (OSError, TimeoutError):
            pass
        finally:
            writer.close()
            try:
                async with asyncio.timeout(1):
                    await writer.wait_closed()
            except (OSError, TimeoutError):
                writer.transport.abort()

    def unlink(self) -> None:
        try:
            st = self.path.lstat()
            if (st.st_dev, st.st_ino) == self.identity:
                self.path.unlink()
        except FileNotFoundError:
            pass

    async def close(self) -> None:
        self.server.close()
        for task in self.connections:
            task.cancel()
        try:
            await asyncio.gather(*self.connections, return_exceptions=True)
            await self.server.wait_closed()
        finally:
            self.unlink()


async def open_endpoint(path: Path, callback: JobHandler) -> JobEndpoint:
    """Bind a fresh socket in an owner-only directory. Never replace a file or listener."""
    path = Path(path)
    endpoint = JobEndpoint(path, callback)
    dirfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        st = os.fstat(dirfd)
        if not path.is_absolute() or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
            raise RuntimeError("job socket directory must be absolute, owner-only and mode 0700")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            # Relative addressing through the pinned directory avoids Linux's sun_path length limit.
            address = str(path)
            if len(os.fsencode(address)) >= 108:
                address = f"/proc/self/fd/{dirfd}/{path.name}"
            listener.bind(address)
            st = os.lstat(address)
            endpoint.identity = st.st_dev, st.st_ino
            os.chmod(address, 0o600)
            # The server's bind address can contain a transient fd number. Unlink by saved identity.
            options = {"cleanup_socket": False} if sys.version_info >= (3, 13) else {}
            endpoint.server = await asyncio.start_unix_server(
                endpoint.accept, sock=listener, limit=MAX_LINE_BYTES, start_serving=False, **options)
            await endpoint.server.start_serving()
        except BaseException:
            if hasattr(endpoint, "server"):
                await endpoint.close()
            else:
                listener.close()
                if hasattr(endpoint, "identity"):
                    endpoint.unlink()
            raise
    finally:
        os.close(dirfd)
    return endpoint


async def _run(path: Path, token: bytes) -> None:
    forwarder = Forwarder(path, token)
    await forwarder.authenticate()
    await build_forward_server(forwarder, job_scoped=True).run_stdio_async()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--socket", type=Path, required=True)
    args = parser.parse_args()
    token = os.environb.pop(TOKEN_ENV.encode(), b"")
    try:
        asyncio.run(_run(args.socket, token))
    except ForwardError as exc:
        print(f"spqr-delegation: {exc}", file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
