"""Single job owner with bounded authenticated local IPC and an optional HTTP door.

Production starts require a verified systemd user service with control-group cleanup.
The public SharedOwner context is also used by fake-agent tests in isolated state.
The HTTP door (httpdoor.py) starts only when --http-bind/--http-port are given,
binds only to a verified Tailscale address, and stays dark until a principal's
registry entry allows the http transport. Worker confinement is enabled by the
daemon's opt-in delegation setting.
"""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import re
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterable, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .config import BridgeConfig, load_config
from .envpolicy import current_depth
from .gate import PrincipalGate
from .registry import RegistryError, authenticate, load_registry
from .store import Store
from .supervisor import BridgeError, Supervisor
from .v2 import _log_auth_failure, prepare_config

MAX_FRAME = 262144
MAX_RESPONSE = 4 * 1024 * 1024
MAX_CONNECTIONS = 32


class _Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Start(_Arguments):
    agent_id: str
    task: str
    workspace: str
    context: str | None = None
    access: Literal["read_only", "write"] = "read_only"
    timeout_seconds: int | None = Field(default=None, ge=1)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    grant_id: str | None = Field(default=None, max_length=32)


class Get(_Arguments):
    task_id: str
    wait_seconds: float = Field(default=0, ge=0, le=10)


class ListTasks(_Arguments):
    limit: int = Field(default=20, ge=1, le=100)


class Cancel(_Arguments):
    task_id: str


def validate_service(unit: str) -> None:
    """Verify actual service-manager and kernel identity, never an argv/env claim."""
    if not re.fullmatch(r"spqr-bridge[-a-z0-9]*\.service", unit):
        raise RuntimeError("a spqr-bridge systemd user service is required")
    result = subprocess.run(
        ["systemctl", "--user", "show", unit, "--property=MainPID,ControlGroup,KillMode,SendSIGKILL"],
        capture_output=True, text=True, timeout=5, check=True)
    props = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    groups = Path("/proc/self/cgroup").read_text().splitlines()
    group = next((line[3:] for line in groups if line.startswith("0::")), None)
    if (props.get("MainPID") != str(os.getpid()) or not group or
            props.get("ControlGroup") != group or props.get("KillMode") != "control-group" or
            props.get("SendSIGKILL") != "yes"):
        raise RuntimeError("service identity or control-group cleanup policy is not verified")
    # A valid service identity alone does not prove a previous generation is empty.
    # At admission only this process may exist anywhere in the unit's cgroup subtree.
    root = Path("/sys/fs/cgroup") / group.lstrip("/")
    pids = set()
    for path in [root / "cgroup.procs", *root.glob("**/cgroup.procs")]:
        pids.update(int(pid) for pid in path.read_text().split())
    if pids != {os.getpid()}:
        raise RuntimeError("service contains other processes; previous generation cleanup is not established")


def _error(code: str, message: str) -> dict:
    return {"ok": False, "error": {"code": code, "message": message}}


class SharedOwner:
    def __init__(self, cfg: BridgeConfig, registry: Path, socket_path: Path,
                 http_bind: str | None = None, http_port: int | None = None,
                 http_names: Iterable[str] = ()):
        self.cfg = prepare_config(cfg)
        self.cfg.check_runtime_roots()
        self.registry = Path(registry).resolve()
        self.socket = Path(socket_path)
        self.http_bind = http_bind
        self.http_port = http_port
        self.http_names = tuple(http_names)
        self.http_server = None
        self.closing = False
        self.sup: Supervisor | None = None
        self.server = None
        self.connections: set[asyncio.Task] = set()
        self.socket_identity = None
        self.socket_lock: int | None = None
        self._rate: dict[bool, tuple[float, float]] = {}

    def take_request(self, now: float | None = None, *, http: bool = False) -> bool:
        """Independent ingress buckets before registry reads: burst 64, sustained 32/sec."""
        now = time.monotonic() if now is None else now
        tokens, last = self._rate.get(http, (64.0, now))
        tokens = min(64.0, tokens + max(0, now - last) * 32)
        accepted = tokens >= 1
        self._rate[http] = (tokens - accepted, now)
        return accepted

    async def __aenter__(self):
        load_registry(self.registry)  # fail before recovery or socket creation
        parent = self.socket.parent
        st = parent.lstat()
        if (not self.socket.is_absolute() or not stat.S_ISDIR(st.st_mode) or
                st.st_uid != os.getuid() or st.st_mode & 0o077):
            raise RuntimeError("socket directory must be absolute, owned by this user and mode 0700")
        protected = [self.registry, parent.resolve(), self.cfg.server.state_dir.resolve()]
        if any(p.is_relative_to(r) for r in self.cfg.server.allowed_roots for p in protected):
            raise RuntimeError("registry, socket and daemon state must be outside all worker roots")
        # Take the state lock first: a live owner holds it for its whole lifetime, so
        # holding it proves a leftover socket is stale (a crash). Only a real socket is
        # removed; any other file or symlink at the path is refused.
        # The socket path gets its own lock too, so an owner of a different state_dir
        # can never mistake a live socket for a stale one.
        self.socket_lock = os.open(str(self.socket) + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
                                   | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(self.socket_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self.socket_lock)
            self.socket_lock = None
            raise RuntimeError("another bridge owner holds this socket path") from None
        try:
            self.sup = Supervisor(self.cfg, Store(self.cfg.server.state_dir))
            if self.cfg.server.delegation:
                self.sup.job_dispatch = self.dispatch_job
            self.sup.worker_protected = tuple(protected)
        except BaseException:
            await self.__aexit__(None, None, None)
            raise
        try:
            st = self.socket.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
                await self.__aexit__(None, None, None)
                raise RuntimeError("socket path is occupied by something else; inspect it")
            self.socket.unlink()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            # Bind directly: asyncio's path= convenience removes pre-existing sockets.
            # bind() instead fails atomically if a competing owner won the path.
            listener.bind(str(self.socket))
            listener.setblocking(False)
            st = self.socket.lstat()
            self.socket_identity = (st.st_dev, st.st_ino)
            self.server = await asyncio.start_unix_server(self._handle, sock=listener,
                                                          limit=MAX_FRAME, start_serving=False)
            self.socket.chmod(0o600)
            await self.server.start_serving()
        except BaseException:
            listener.close()
            await self.__aexit__(None, None, None)
            raise
        if self.http_bind is not None:
            try:
                from .httpdoor import HttpDoor, local_addresses, validate_http_bind
                bind = validate_http_bind(self.http_bind, local_addresses())
                self.http_server = HttpDoor(self, bind, self.http_port, self.http_names)
                await self.http_server.start()
            except BaseException:
                await self.__aexit__(None, None, None)
                raise
        return self

    async def __aexit__(self, *_):
        self.closing = True
        if self.http_server is not None:
            await self.http_server.close()
            self.http_server = None
        # Cancel connections first: on 3.12+ wait_closed() waits for every open client,
        # so one idle peer would hold shutdown past systemd's stop timeout.
        if self.server is not None:
            self.server.close()
        for task in list(self.connections):
            task.cancel()
        if self.connections:
            await asyncio.gather(*list(self.connections), return_exceptions=True)
        if self.server is not None:
            await self.server.wait_closed()
        if self.sup is not None:
            await self.sup.shutdown()
        if self.socket_identity is not None:
            try:
                st = self.socket.lstat()
                if (st.st_dev, st.st_ino) == self.socket_identity:
                    self.socket.unlink()
            except FileNotFoundError:
                pass
        if self.socket_lock is not None:
            os.close(self.socket_lock)  # releases the flock; the lock file itself stays
            self.socket_lock = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        task = asyncio.current_task()
        accepted = len(self.connections) < MAX_CONNECTIONS
        if accepted:
            self.connections.add(task)
        try:
            if not accepted:
                response = _error("busy", "too many bridge connections")
            elif not self.take_request():
                response = _error("rate_limited", "bridge request rate exceeded; wait before retrying")
            else:
                # The private socket is local, and the peer must have the owner's kernel UID.
                peer = writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                _, uid, _ = struct.unpack("3i", peer)
                if uid != os.getuid():
                    response = _error("unauthenticated", "authentication required")
                else:
                    async with asyncio.timeout(15):
                        line = await reader.readline()
                        if not line.endswith(b"\n") or len(line) > MAX_FRAME:
                            raise ValueError("frame")
                        response = await self.dispatch(json.loads(line))
            wire = json.dumps(response, ensure_ascii=True).encode() + b"\n"
            if len(wire) > MAX_RESPONSE:
                wire = json.dumps(_error("response_too_large", "result exceeds the IPC frame limit")).encode() + b"\n"
            writer.write(wire)
            async with asyncio.timeout(5):
                await writer.drain()
        except TimeoutError:
            writer.transport.abort()
        except (ValueError, UnicodeError):
            writer.write(json.dumps(_error("invalid_request", "invalid or oversized request")).encode() + b"\n")
            try:
                async with asyncio.timeout(5):
                    await writer.drain()
            except (ConnectionError, OSError, TimeoutError):
                writer.transport.abort()
        except (ConnectionError, OSError):
            pass  # disconnect does not shut down the Supervisor or admitted jobs
        except Exception:
            # Never leak raw validation/protocol exceptions containing credentials or task text.
            writer.write(json.dumps(_error("internal_error", "bridge request failed")).encode() + b"\n")
        finally:
            writer.close()
            try:
                async with asyncio.timeout(1):
                    await writer.wait_closed()
            except (ConnectionError, OSError, TimeoutError):
                writer.transport.abort()
            if accepted:
                self.connections.discard(task)

    async def dispatch(self, request: object, transport: str = "stdio") -> dict:
        if self.closing:
            return _error("shutting_down", "bridge is shutting down")
        if (not isinstance(request, dict) or set(request) - {"token", "tool", "arguments", "principal_id"}
                or not isinstance(request.get("token"), str) or len(request["token"]) > 4096):
            return _error("invalid_request", "invalid request")
        try:
            auth = authenticate(load_registry(self.registry), request["token"].encode(), transport)
        except RegistryError:
            auth = None
        tool = request.get("tool")
        if auth is None or (tool != "hello" and request.get("principal_id") != auth.principal_id):
            _log_auth_failure(self.cfg.server.state_dir, "bad_credential")
            return _error("unauthenticated", "authentication required")
        gate = PrincipalGate(self.sup, self.registry, auth)
        args = request.get("arguments")
        if not isinstance(args, dict):
            return _error("invalid_arguments", "arguments must be an object")
        try:
            if tool == "hello":
                _Arguments.model_validate(args)
                gate._audit("hello", "ok")
                result = {"principal_id": auth.principal_id}
            elif tool == "check":
                _Arguments.model_validate(args)
                result = {"principal_id": auth.principal_id}
            elif tool == "list_agents":
                _Arguments.model_validate(args)
                result = gate.list_agents()
            elif tool == "start_task":
                result = await gate.start(**Start.model_validate(args).model_dump())
            elif tool == "list_tasks":
                result = await gate.list_tasks(ListTasks.model_validate(args).limit)
            elif tool == "get_task":
                arg = Get.model_validate(args)
                result = await gate.wait(arg.task_id, arg.wait_seconds)
            elif tool == "cancel_task":
                result = await gate.cancel(Cancel.model_validate(args).task_id)
            else:
                return _error("unknown_tool", "unknown bridge tool")
            return {"ok": True, "result": result}
        except ValidationError:
            return _error("invalid_arguments", "invalid tool arguments")
        except BridgeError as error:
            return _error(error.code, str(error))

    async def dispatch_job(self, task_id: str, token: str, tool: str, args: dict) -> dict:
        if self.closing or not self.cfg.server.delegation:
            return _error("unauthenticated", "authentication required")
        try:
            job = self.sup.authenticate_job(task_id, token)
            gate = PrincipalGate(self.sup, self.registry, job.origin, parent=job)
            if tool in ("hello", "check"):
                _Arguments.model_validate(args)
                result = {"principal_id": "job"}
            elif tool == "list_agents":
                _Arguments.model_validate(args)
                result = gate.list_agents()
            elif tool == "start_task":
                result = await gate.start(**Start.model_validate(args).model_dump())
            elif tool == "get_task":
                arg = Get.model_validate(args)
                result = await gate.wait(arg.task_id, arg.wait_seconds)
            elif tool == "cancel_task":
                result = await gate.cancel(Cancel.model_validate(args).task_id)
            else:
                return _error("unknown_tool", "unknown bridge tool")
            self.sup.authenticate_job(task_id, token)
            return {"ok": True, "result": result}
        except ValidationError:
            return _error("invalid_arguments", "invalid tool arguments")
        except BridgeError as error:
            return _error(error.code, str(error))


async def serve(cfg, registry, socket_path, http_bind=None, http_port=None, http_names=()):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    async with SharedOwner(cfg, registry, socket_path, http_bind, http_port, http_names):
        await stop.wait()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", required=True)
    parser.add_argument("--registry", required=True, type=Path)
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--service-unit", required=True)
    parser.add_argument("--http-bind")
    parser.add_argument("--http-port", type=int)
    parser.add_argument("--http-name", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        if current_depth():
            raise RuntimeError("bridge-launched workers cannot start a daemon")
        if (args.http_bind is None) != (args.http_port is None):
            raise RuntimeError("--http-bind and --http-port must be given together")
        if args.http_port is not None and not 1 <= args.http_port <= 65535:
            raise RuntimeError("--http-port out of range")
        validate_service(args.service_unit)
        asyncio.run(serve(load_config(args.config), args.registry, args.socket,
                          args.http_bind, args.http_port, tuple(args.http_name)))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        print("spqr-bridge-daemon: startup failed; check service identity, config and private paths", file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
