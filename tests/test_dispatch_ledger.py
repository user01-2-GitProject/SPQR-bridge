"""Exercise the Dispatch Ledger through both actual authenticated MCP forwarders."""

import asyncio
import json
import sys

from mcp import Client
from mcp.client.stdio import StdioServerParameters
import pytest

from spqr_bridge.config import load_config
from spqr_bridge.daemon import SharedOwner
from spqr_bridge.httpdoor import HttpDoor
from v2_helpers import TOKENS, registry_text, write_registry


FIELDS = {"task_id", "agent_id", "state", "created_at", "started_at", "finished_at"}


def payload(response):
    assert not response.is_error, response
    if response.structured_content is not None:
        data = response.structured_content
        return data["result"] if set(data) == {"result"} else data
    return json.loads(response.content[0].text)


@pytest.mark.parametrize("transport", ["unix", "http"])
async def test_ledger_recovers_own_tasks_only(env_setup, transport):
    cfg_text, workspace, _, tmp = env_setup
    cfg = tmp / "bridge.toml"
    cfg.write_text(cfg_text())
    principals = {who: {"transports": ["stdio", "http"]} for who in TOKENS}
    registry = write_registry(tmp / "registry.toml", registry_text(workspace, principals=principals))
    control = tmp / "control"
    control.mkdir(mode=0o700)
    sock = control / "bridge.sock"

    for who, token in TOKENS.items():
        path = tmp / f"{who}.token"
        path.write_text(token)
        path.chmod(0o600)

    def client(who, endpoint):
        module, flag = ("forward", "--socket") if transport == "unix" else ("httpforward", "--url")
        args = ["-m", f"spqr_bridge.{module}", flag, endpoint, "--token-file", str(tmp / f"{who}.token")]
        return Client(StdioServerParameters(command=sys.executable, args=args), read_timeout_seconds=20)

    async with SharedOwner(load_config(cfg), registry, sock) as owner:
        door = None
        endpoint = str(sock)
        if transport == "http":
            door = HttpDoor(owner, "127.0.0.1", 0)
            await door.start()
            endpoint = f"http://127.0.0.1:{door.server.sockets[0].getsockname()[1]}"
        try:
            # A legacy direct-stdio job is unowned and must also stay invisible.
            owner.sup.store.create({"task_id": "legacy", "agent_id": "claude", "access": "read_only",
                                    "workspace": str(workspace), "timeout_s": 5, "request_hash": "legacy"})
            async with client("caesar", endpoint) as caesar:
                schema = next(t.input_schema for t in (await caesar.list_tools()).tools if t.name == "list_tasks")
                assert set(schema["properties"]) == {"limit"}
                assert payload(await caesar.call_tool("list_tasks", {})) == {"tasks": []}
                args = {"agent_id": "claude", "workspace": str(workspace)}
                first, second = [
                    payload(await caesar.call_tool("start_task", dict(args, task=f"private-task-{i}")))["task_id"]
                    for i in range(2)
                ]
            async with client("iggy", endpoint) as iggy:
                foreign = payload(await iggy.call_tool("start_task", dict(args, task="foreign-task")))["task_id"]
                assert [r["task_id"] for r in payload(await iggy.call_tool("list_tasks", {}))["tasks"]] == [foreign]
            # Connect again, as a fresh chat would, without supplying any known task ID.
            async with client("caesar", endpoint) as caesar:
                records = payload(await caesar.call_tool("list_tasks", {}))["tasks"]
                assert [r["task_id"] for r in records] == [second, first]
                assert all(set(r) == FIELDS and r["agent_id"] == "claude" for r in records)
                assert [r["task_id"] for r in payload(await caesar.call_tool("list_tasks", {"limit": 1}))["tasks"]] == [second]
                for invalid in ({"limit": 0}, {"limit": 101}, {"limit": True}):
                    assert (await caesar.call_tool("list_tasks", invalid)).is_error
                await asyncio.gather(*(caesar.call_tool("get_task", {"task_id": tid, "wait_seconds": 10})
                                       for tid in (first, second)))
                records = payload(await caesar.call_tool("list_tasks", {}))["tasks"]
                for row in records:
                    assert row["state"] == "succeeded"
                    assert row["created_at"] <= row["started_at"] <= row["finished_at"]
        finally:
            if door:
                await door.close()


async def test_ledger_dispatch_checks_ownership_after_restart(env_setup):
    """Use the real dispatcher and database without opening a network listener."""
    from spqr_bridge.store import Store
    from spqr_bridge.supervisor import Supervisor

    cfg_text, workspace, state, tmp = env_setup
    cfg = tmp / "bridge.toml"
    cfg.write_text(cfg_text())
    registry = write_registry(tmp / "registry.toml", registry_text(workspace))
    common = {"agent_id": "claude", "access": "read_only", "workspace": str(workspace),
              "timeout_s": 5, "request_hash": "not-for-ledger"}
    store = Store(state)
    try:
        for tid, principal in (("first", "caesar"), ("second", "caesar"), ("legacy", None), ("foreign", "iggy")):
            store.create(dict(common, task_id=tid, principal_id=principal))
        store.mark_running("first")
        store.finish("first", "succeeded", result_text="agent-claimed-secret")
    finally:
        store.close()

    owner = SharedOwner(load_config(cfg), registry, tmp / "not-opened.sock")
    owner.sup = Supervisor(owner.cfg, Store(state))

    async def list_as(who, args, bind=None):
        return await owner.dispatch({"token": TOKENS[who], "tool": "list_tasks",
                                     "principal_id": bind or who, "arguments": args})

    try:
        response = await list_as("caesar", {})
        rows = response["result"]["tasks"]
        assert [(row["task_id"], row["state"]) for row in rows] == [
            ("second", "interrupted"), ("first", "succeeded")]
        assert all(set(row) == FIELDS for row in rows)
        assert (await list_as("caesar", {"limit": 1}))["result"]["tasks"] == rows[:1]
        assert [r["task_id"] for r in (await list_as("iggy", {}))["result"]["tasks"]] == ["foreign"]
        assert (await list_as("iggy", {}, bind="caesar"))["error"]["code"] == "unauthenticated"
        for invalid in ({"limit": 0}, {"limit": 101}, {"limit": True}, {"limit": 1.0},
                        {"principal_id": "iggy"}):
            assert (await list_as("caesar", invalid))["error"]["code"] == "invalid_arguments"
        assert owner.sup.store.db.execute(
            "SELECT count(*) FROM audit_events WHERE principal_id='caesar' "
            "AND tool='list_tasks' AND outcome='ok'"
        ).fetchone()[0] == 2
        registry.write_text(registry_text(workspace, principals={"caesar": {"enabled": False}}))
        assert (await list_as("caesar", {}))["error"]["code"] == "unauthenticated"
    finally:
        await owner.sup.shutdown()
