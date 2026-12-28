import asyncio
import errno
import os
import socket
from pathlib import Path

import pytest
from mcp import Client

from spqr_bridge.delegation_ipc import _dispatch, open_endpoint
from spqr_bridge.forward import ForwardError, Forwarder, build_forward_server


@pytest.fixture
def socket_dir(tmp_path):
    directory = tmp_path / "ipc"
    directory.mkdir(mode=0o700)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        short = Path(f"/proc/self/fd/{fd}")
        with socket.socket(socket.AF_UNIX) as sock:
            try:
                sock.bind(str(short / "probe"))
            except PermissionError as exc:
                pytest.skip(f"execution sandbox denied Unix socket bind: {exc}")
        (directory / "probe").unlink()
        yield directory, short
    finally:
        os.close(fd)


async def test_wire_arguments_cannot_override_job_identity():
    calls = []

    async def dispatch(token, tool, args):
        calls.append((token, tool, args))
        return {"ok": True}

    wire = {"token": "job-token", "tool": "start_task", "arguments": {}, "principal_id": "job"}
    assert await _dispatch(wire | {"parent": "untrusted"}, dispatch) == {
        "ok": False, "error": {"code": "invalid_request", "message": "invalid request"}
    }
    assert (await _dispatch(wire | {"principal_id": "slot"}, dispatch))["error"]["code"] == "unauthenticated"
    assert (await _dispatch(wire | {"tool": "exchange_token"}, dispatch))["error"]["code"] == "unknown_tool"
    assert calls == []
    assert await _dispatch(wire, dispatch) == {"ok": True}
    assert calls == [("job-token", "start_task", {})]


async def test_job_mcp_result_fields_without_socket():
    child = {"task_id": "child", "level": 2}
    completed = child | {"terminal": True, "state": "succeeded", "result_text": "done"}

    class StubForwarder:
        async def check(self):
            pass

        async def call(self, tool, arguments):
            if tool == "start_task":
                return child
            if tool == "get_task" and arguments["task_id"] == child["task_id"]:
                return completed
            raise ForwardError("unknown_task: task not found")

    async with Client(build_forward_server(StubForwarder(), job_scoped=True)) as client:
        tools = {tool.name for tool in (await client.list_tools()).tools}
        assert "list_tasks" not in tools
        started = await client.call_tool("start_task", {"agent_id": "codex", "task": "2", "workspace": "/job"})
        assert not started.is_error
        assert started.structured_content == child
        got = await client.call_tool("get_task", {"task_id": started.structured_content["task_id"]})
        assert not got.is_error
        assert got.structured_content == completed
        assert (await client.call_tool("get_task", {"task_id": "other"})).is_error
        assert (await client.call_tool("list_tasks", {})).is_error


async def test_job_socket_authentication_and_cleanup(socket_dir):
    async def dispatch(token, tool, args):
        if token != "own-job-token":
            return {"ok": False, "error": {"code": "unauthenticated", "message": "authentication required"}}
        result = {"principal_id": "job"} if tool in {"hello", "check"} else {"agents": ["worker"]}
        return {"ok": True, "result": result}

    directory, short = socket_dir
    path = directory / "job.sock"
    connect = short / path.name
    endpoint = await open_endpoint(path, dispatch)
    try:
        assert path.stat().st_mode & 0o777 == 0o600
        for credential in (b"other-job-token", b"forged-token"):
            with pytest.raises(ForwardError, match="unauthenticated"):
                await Forwarder(connect, credential).authenticate()
        forward = Forwarder(connect, b"own-job-token")
        await forward.authenticate()
        assert await forward.call("list_agents", {}) == {"agents": ["worker"]}

        reader, writer = await asyncio.open_unix_connection(connect)
        try:
            writer.write(b'{"token":"own-job-token","tool":"list_agents","arguments":{},"parent":"fake"}\n')
            assert b"invalid_request" in await reader.readline()
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await endpoint.close()
    assert not path.exists()
    with pytest.raises(ForwardError, match="unavailable"):
        await forward.call("list_agents", {})


async def test_existing_job_socket_path_is_never_replaced(socket_dir):
    path = socket_dir[0] / "job.sock"
    path.write_text("existing")

    async def dispatch(token, tool, args):
        raise AssertionError("no request expected")

    with pytest.raises(OSError) as error:
        await open_endpoint(path, dispatch)
    assert error.value.errno == errno.EADDRINUSE
    assert path.read_text() == "existing"
