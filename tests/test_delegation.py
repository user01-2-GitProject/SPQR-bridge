"""Daemon delegation policy and lifecycle with an explicitly simulated worker boundary.

Socket and OS confinement integration are covered separately.
"""

import asyncio
import hashlib
import tomllib
from dataclasses import dataclass
from pathlib import Path

import pytest
from pydantic import ValidationError

from spqr_bridge import delegation_ipc, supervisor
from spqr_bridge.config import BridgeConfig
from spqr_bridge.daemon import SharedOwner
from spqr_bridge.gate import PrincipalGate
from spqr_bridge.procs import ProcResult
from spqr_bridge.store import Store
from spqr_bridge.supervisor import BridgeError, Supervisor

from v2_helpers import TOKENS, registry_text, soon, write_registry


@dataclass
class Worker:
    spec: object
    stop: asyncio.Event
    exit: asyncio.Future

    @property
    def token(self):
        return self.spec.env.get(delegation_ipc.TOKEN_ENV)

    def finish(self, result=None):
        self.exit.set_result(result or ProcResult(
            "exited", 0, stdout=b'{"type":"item.completed","item":{"type":"agent_message","text":"done"}}\n'
                                b'{"type":"turn.completed"}\n'))


@pytest.fixture
async def make_owner(env_setup, monkeypatch):
    monkeypatch.delenv("SPQR_BRIDGE_DEPTH", raising=False)
    text, ws, state, tmp = env_setup
    control = tmp / "control"
    control.mkdir(mode=0o700)
    (ws / "left").mkdir()
    (ws / "right").mkdir()
    (ws / "left" / "escape").symlink_to(ws / "right")
    workers = {}
    opened = {}

    async def run(spec, stop):
        tid = Path(spec.cwd).readlink()
        job = next(j for j in owner.sup._jobs.values() if j.ws.launch_cwd == spec.cwd)
        assert tid == job.ws.path
        done = asyncio.get_running_loop().create_future()
        workers[job.tid] = Worker(spec, stop, done)
        waiter = asyncio.create_task(stop.wait())
        try:
            finished, _ = await asyncio.wait([done, waiter], timeout=spec.timeout,
                                             return_when=asyncio.FIRST_COMPLETED)
            if done in finished:
                return done.result()
            return ProcResult("stopped" if waiter in finished else "timeout", -15)
        finally:
            if spec.on_end:
                spec.on_end()
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)

    async def endpoint(path, callback):
        tid = path.parent.name
        opened[tid] = callback

        class Endpoint:
            async def close(self):
                opened.pop(tid)

        return Endpoint()

    monkeypatch.setattr(supervisor, "run_group", run)
    monkeypatch.setattr(delegation_ipc, "open_endpoint", endpoint)
    owner = None

    def make(**overrides):
        nonlocal owner
        data = tomllib.loads(text())
        data["server"].update(delegation=True, **overrides)
        data["agents"]["codex"]["allow_write"] = True
        data["agents"]["command"] = {
            "adapter": "command", "binary": "/usr/bin/true", "enabled": True,
            "env_passthrough": [delegation_ipc.TOKEN_ENV],
        }
        reg = write_registry(tmp / "registry.toml", registry_text(
            ws, principals={"caesar": {"agents": ["codex", "claude", "command", "nostdin"]}},
            grants={
                "work": {"principal": "caesar", "access": "write", "agents": ["codex", "claude"],
                         "max_rounds": 10},
                "other": {"principal": "caesar", "access": "write"},
                "remote": {"principal": "iggy", "access": "write"},
            }))
        owner = SharedOwner(BridgeConfig.model_validate(data), reg, control / "bridge.sock")
        # Install the same supervisor hooks without binding the control socket.
        owner.sup = Supervisor(owner.cfg, Store(state))
        owner.sup.job_dispatch = owner.dispatch_job
        owner.sup.worker_protected = (reg, state, control)
        return owner, ws, workers, opened

    yield make
    if owner is not None and not owner.sup._closed:
        await owner.sup.shutdown()


async def root_call(owner, workspace, *, who="caesar", **kw):
    args = dict(agent_id="codex", task="root", workspace=str(workspace), **kw)
    return await owner.dispatch(dict(token=TOKENS[who], principal_id=who, tool="start_task", arguments=args))


async def child_call(owner, tid, token, workspace, **kw):
    args = dict(agent_id="codex", task="child", workspace=str(workspace))
    args.update(kw)
    return await owner.dispatch_job(tid, token, "start_task", args)


def result(response):
    assert response["ok"], response
    return response["result"]


def error(response, code):
    assert response["error"]["code"] == code, response


async def worker_for(workers, tid):
    async with asyncio.timeout(2):
        while tid not in workers:
            await asyncio.sleep(0)
    return workers[tid]


async def test_three_level_write_chain_at_concurrency_two_and_unrelated_writer(make_owner, monkeypatch):
    owner, ws, workers, opened = make_owner()
    root = result(await root_call(owner, ws, grant_id="work", access="write"))
    root_id = root["task_id"]
    r = await worker_for(workers, root_id)
    assert root["level"] == 1 and root["root_task_id"] == root_id and root["parent_task_id"] is None
    queued = result(await root_call(owner, ws, who="iggy", grant_id="remote", access="write"))["task_id"]
    assert queued not in workers
    monkeypatch.delenv("SPQR_BRIDGE_DEPTH", raising=False)
    r.spec.env.pop("SPQR_BRIDGE_DEPTH", None)
    child = result(await child_call(owner, root_id, r.token, ws / "left", access="write",
                                    idempotency_key="child"))
    child_id = child["task_id"]
    c = await worker_for(workers, child_id)
    assert (child["root_task_id"], child["parent_task_id"], child["level"], child["grant_id"]) == (
        root_id, root_id, 2, "work")
    assert r.token != c.token
    assert r.spec.pass_fds == c.spec.pass_fds == ()
    assert all(r.token not in value for value in r.spec.argv)
    assert owner.sup._jobs[root_id].credential_digest == hashlib.sha256(r.token.encode()).hexdigest()
    replay = result(await child_call(owner, root_id, r.token, ws / "left", access="write",
                                     idempotency_key="child"))
    assert replay["replayed"] and replay["task_id"] == child_id
    error(await child_call(owner, root_id, r.token, ws, access="write"), "child_busy")
    error(await owner.dispatch_job(child_id, r.token, "hello", {}), "unauthenticated")
    grand = result(await child_call(owner, child_id, c.token, ws / "left", access="write"))
    grand_id = grand["task_id"]
    g = await worker_for(workers, grand_id)
    assert (grand["root_task_id"], grand["parent_task_id"], grand["level"]) == (root_id, child_id, 3)
    assert grand_id not in opened and g.token is None and queued not in workers
    error(await child_call(owner, grand_id, c.token, ws / "left"), "unauthenticated")
    # Defense in depth. Even an internal call with an authenticated level-3 context cannot create level 4.
    job = owner.sup._jobs[grand_id]
    with pytest.raises(BridgeError, match="recursion_denied"):
        await PrincipalGate(owner.sup, owner.registry, job.origin, parent=job).start(
            "codex", "fourth", None, str(ws / "left"))
    error(await owner.dispatch_job(root_id, r.token, "get_task", {"task_id": grand_id}), "unknown_task")
    error(await owner.dispatch_job(child_id, c.token, "get_task", {"task_id": root_id}), "unknown_task")
    error(await owner.dispatch_job(root_id, r.token, "get_task", {"task_id": queued}), "unknown_task")
    g.finish()
    assert result(await owner.dispatch_job(child_id, c.token, "get_task",
                                           {"task_id": grand_id, "wait_seconds": 1}))["terminal"]
    assert queued not in workers
    c.finish()
    assert result(await owner.dispatch_job(root_id, r.token, "get_task",
                                           {"task_id": child_id, "wait_seconds": 1}))["terminal"]
    error(await owner.dispatch_job(child_id, c.token, "hello", {}), "unauthenticated")
    r.finish()
    await worker_for(workers, queued)
    error(await owner.dispatch_job(root_id, r.token, "hello", {}), "unauthenticated")
    error(await owner.dispatch(dict(token=r.token, tool="hello", arguments={})), "unauthenticated")


async def test_scope_only_attenuates_and_rejects_forgery(make_owner):
    owner, ws, workers, _ = make_owner()
    root_id = result(await root_call(owner, ws / "left", grant_id="work", timeout_seconds=10))["task_id"]
    r = await worker_for(workers, root_id)
    error(await child_call(owner, root_id, "fake", ws / "left"), "unauthenticated")
    error(await child_call(owner, root_id, TOKENS["caesar"], ws / "left"), "unauthenticated")
    error(await child_call(owner, root_id, r.token, ws / "left", access="write"), "access_denied")
    error(await child_call(owner, root_id, r.token, ws, task="outside"), "workspace_denied")
    error(await child_call(owner, root_id, r.token, ws / "left" / "escape"), "workspace_denied")
    error(await child_call(owner, root_id, r.token, ws / "left", grant_id="other"), "grant_denied")
    error(await child_call(owner, root_id, r.token, ws / "left", agent_id="nostdin"), "agent_denied")
    error(await child_call(owner, root_id, r.token, ws / "left", timeout_seconds=10), "timeout_denied")
    error(await child_call(owner, root_id, r.token, ws / "left", level=1), "invalid_arguments")
    child_id = result(await child_call(owner, root_id, r.token, ws / "left"))["task_id"]
    c = await worker_for(workers, child_id)
    assert 0 < c.spec.timeout < r.spec.timeout <= 10


@pytest.mark.parametrize("mode", ["cancel", "finish", "disable_slot", "revoke_grant", "expire_grant",
                                 "timeout", "shutdown"])
async def test_parent_stop_cascades_and_kills_credentials(make_owner, mode):
    owner, ws, workers, _ = make_owner()
    root_id = result(await root_call(owner, ws, grant_id="work",
                                     timeout_seconds=2 if mode == "timeout" else 10))["task_id"]
    r = await worker_for(workers, root_id)
    child_id = result(await child_call(owner, root_id, r.token, ws))["task_id"]
    c = await worker_for(workers, child_id)
    if mode == "cancel":
        await owner.sup.cancel(root_id)
    elif mode == "finish":
        r.finish()
    elif mode in ("disable_slot", "revoke_grant", "expire_grant"):
        grants = {} if mode == "revoke_grant" else {
            "work": {"principal": "caesar", "access": "write",
                     "expires_at": soon(-1 / 120) if mode == "expire_grant" else soon()}}
        write_registry(owner.registry, registry_text(
            ws, principals={"caesar": {"enabled": mode != "disable_slot"}}, grants=grants))
    elif mode == "shutdown":
        await owner.sup.shutdown()
        error(await owner.dispatch_job(root_id, r.token, "hello", {}), "unauthenticated")
        error(await owner.dispatch_job(child_id, c.token, "hello", {}), "unauthenticated")
        return
    async with asyncio.timeout(3):
        while not (await owner.sup.get(root_id))["terminal"]:
            await asyncio.sleep(0.01)
    assert (await owner.sup.get(child_id))["terminal"]
    assert mode != "timeout" or (await owner.sup.get(root_id))["state"] == "timed_out"
    error(await owner.dispatch_job(root_id, r.token, "hello", {}), "unauthenticated")
    error(await owner.dispatch_job(child_id, c.token, "hello", {}), "unauthenticated")


async def test_default_off_command_without_credentials_and_lowered_depth(make_owner, monkeypatch):
    owner, ws, workers, opened = make_owner(delegation_max_level=2)
    assert not BridgeConfig.model_validate(
        {"server": {"state_dir": owner.cfg.server.state_dir, "allowed_roots": [ws]}}).server.delegation
    with pytest.raises(ValidationError):
        BridgeConfig.model_validate({"server": {"state_dir": owner.cfg.server.state_dir,
                                                "allowed_roots": [ws], "delegation_max_level": 4}})
    monkeypatch.setenv(delegation_ipc.TOKEN_ENV, "operator-marker")
    cmd = result(await owner.dispatch(dict(token=TOKENS["caesar"], principal_id="caesar", tool="start_task",
                                           arguments={"agent_id": "command", "task": "command",
                                                      "workspace": str(ws)})))["task_id"]
    assert (await worker_for(workers, cmd)).token is None and cmd not in opened
    root_id = result(await root_call(owner, ws))["task_id"]
    r = await worker_for(workers, root_id)
    child_id = result(await child_call(owner, root_id, r.token, ws))["task_id"]
    assert (await worker_for(workers, child_id)).token is None and child_id not in opened
    error(await child_call(owner, child_id, r.token, ws), "unauthenticated")


async def test_switch_off_launches_without_credential(make_owner, monkeypatch):
    owner, ws, workers, opened = make_owner()
    await owner.sup.shutdown()
    data = owner.cfg.model_dump()
    data["server"]["delegation"] = False
    owner.cfg = BridgeConfig.model_validate(data)
    owner.sup = Supervisor(owner.cfg, Store(owner.cfg.server.state_dir))
    owner.sup.job_dispatch = owner.dispatch_job
    tid = result(await root_call(owner, ws))["task_id"]
    worker = await worker_for(workers, tid)
    assert worker.token is None and tid not in opened
    assert worker.spec.argv[0] == str(owner.cfg.agents["codex"].binary)
    error(await child_call(owner, tid, TOKENS["caesar"], ws), "unauthenticated")
    monkeypatch.setenv("SPQR_BRIDGE_DEPTH", "1")
    error(await root_call(owner, ws), "recursion_denied")


async def test_tree_round_budget_cannot_be_reset_by_agent_or_workspace(make_owner):
    owner, ws, workers, _ = make_owner()
    root_id = result(await root_call(owner, ws))["task_id"]
    root = await worker_for(workers, root_id)
    for n in range(4):
        aid = "codex" if n % 2 == 0 else "claude"
        child_id = result(await child_call(
            owner, root_id, root.token, ws / ("left" if n < 2 else "right"), agent_id=aid))["task_id"]
        worker = await worker_for(workers, child_id)
        message = f"distinct progress {n}"
        if aid == "claude":
            data = '{"type":"result","subtype":"success","is_error":false,"result":"' + message + '"}'
        else:
            data = ('{"type":"item.completed","item":{"type":"agent_message","text":"' + message + '"}}\n'
                    '{"type":"turn.completed"}')
        worker.finish(ProcResult("exited", 0, stdout=data.encode() + b"\n"))
        assert (await owner.sup.wait(child_id, 1))["state"] == "succeeded"
    error(await child_call(owner, root_id, root.token, ws, agent_id="nostdin"), "round_cap_reached")
    error(await root_call(owner, ws), "round_cap_reached")


async def test_tree_has_hard_total_even_with_max_grant(make_owner):
    owner, ws, workers, _ = make_owner()
    root_id = result(await root_call(owner, ws, grant_id="work"))["task_id"]
    root = await worker_for(workers, root_id)
    for n in range(9):
        child_id = result(await child_call(owner, root_id, root.token, ws, task=f"child {n}"))["task_id"]
        worker = await worker_for(workers, child_id)
        worker.finish(ProcResult("exited", 0, stdout=(
            '{"type":"item.completed","item":{"type":"agent_message","text":"progress %d"}}\n'
            '{"type":"turn.completed"}\n' % n).encode()))
        assert (await owner.sup.wait(child_id, 1))["state"] == "succeeded"
    assert owner.sup.store.tree_size(root_id) == 10
    error(await child_call(owner, root_id, root.token, ws), "tree_cap_reached")


async def test_child_usage_exhaustion_stops_ancestors_and_agent(make_owner):
    owner, ws, workers, _ = make_owner()
    root_id = result(await root_call(owner, ws, grant_id="work"))["task_id"]
    root = await worker_for(workers, root_id)
    child_id = result(await child_call(owner, root_id, root.token, ws, agent_id="claude"))["task_id"]
    child = await worker_for(workers, child_id)
    child.finish(ProcResult(
        "exited", 1, stdout=b'{"type":"result","subtype":"error_during_execution","is_error":true,'
                            b'"result":"Claude AI usage limit reached|1792600000"}\n'))
    assert (await owner.sup.wait(child_id, 1))["state"] == "usage_exhausted"
    assert (await owner.sup.wait(root_id, 1))["state"] == "cancelled"
    assert owner.sup.store.tree_usage_exhausted(root_id)
    assert owner.sup.store.usage_stopped("claude", 0)
    error(await child_call(owner, root_id, root.token, ws, agent_id="codex"), "unauthenticated")


async def test_restart_keeps_lineage_and_does_not_recover_credentials(make_owner):
    owner, ws, workers, _ = make_owner()
    root_id = result(await root_call(owner, ws))["task_id"]
    root = await worker_for(workers, root_id)
    child_id = result(await child_call(owner, root_id, root.token, ws))["task_id"]
    child = await worker_for(workers, child_id)
    await owner.sup.shutdown()
    owner.sup = Supervisor(owner.cfg, Store(owner.cfg.server.state_dir))
    owner.sup.job_dispatch = owner.dispatch_job
    row = owner.sup.store.get(child_id)
    assert row["level"] == 2 and row["parent_task_id"] == row["root_task_id"] == root_id
    assert row["state"] in ("cancelled", "interrupted")
    assert root.token not in repr(row) and child.token not in repr(row)
    error(await owner.dispatch_job(root_id, root.token, "hello", {}), "unauthenticated")
    error(await owner.dispatch_job(child_id, child.token, "hello", {}), "unauthenticated")


@pytest.mark.parametrize("protected", ["registry", "socket", "state"])
async def test_daemon_refuses_control_paths_in_worker_roots(env_setup, protected):
    text, ws, state, tmp = env_setup
    data = tomllib.loads(text())
    data["server"]["delegation"] = True
    if protected == "state":
        state = ws / "state"
        data["server"]["state_dir"] = str(state)
    registry = write_registry((ws if protected == "registry" else tmp) / "registry.toml", registry_text(ws))
    control = (ws if protected == "socket" else tmp) / "control"
    control.mkdir(mode=0o700)
    owner = SharedOwner(BridgeConfig.model_validate(data), registry, control / "bridge.sock")
    with pytest.raises(RuntimeError, match="outside all worker roots"):
        async with owner:
            pytest.fail("opened the owner using a protected worker root")
    assert not state.exists()


async def test_plaintext_job_credential_is_not_kept_in_results_or_receipts(make_owner):
    owner, ws, workers, _ = make_owner()
    root_id = result(await root_call(owner, ws))["task_id"]
    root = await worker_for(workers, root_id)
    child_id = result(await child_call(owner, root_id, root.token, ws, idempotency_key=root.token))["task_id"]
    assert owner.sup.store.receipt(f"job:{root_id}", root.token) is None
    c = await worker_for(workers, child_id)
    c.finish()
    await owner.sup.wait(child_id, 1)
    escaped = r"\u0073" + root.token[1:]
    root.finish(ProcResult("exited", 0, stderr=root.token.encode(), stdout=(
        '{"type":"thread.started","thread_id":"' + escaped + '"}\n'
        '{"type":"item.completed","item":{"type":"agent_message","text":"' + escaped + '"}}\n'
        '{"type":"turn.completed"}\n').encode()))
    output = await owner.sup.wait(root_id, 1)
    assert output["state"] == "succeeded"
    assert output["result_text"] == output["session_id"] == output["stderr_tail"] == "[REDACTED]"


async def test_real_confined_three_level_chain_over_job_mcp(env_setup, monkeypatch):
    """A no-provider fake Codex invokes the same stdio MCP helper as a real worker."""
    import os

    monkeypatch.delenv("SPQR_BRIDGE_DEPTH", raising=False)
    monkeypatch.setenv("HOME", str(env_setup[3] / "test-home"))
    conf, ws, _, tmp = env_setup
    data = tomllib.loads(conf())
    data["server"].update(delegation=True, default_timeout_seconds=30)
    binary = tmp / "fake-codex-chain"
    binary.write_text("""#!/usr/bin/python3
import asyncio
import json
import os
from pathlib import Path
import sys

level = int(sys.stdin.read())
socket = Path("/run/spqr-job/socket")
if level == 3:
    assert not socket.exists()
    assert "SPQR_DELEGATION_TOKEN" not in os.environ
    result = "level 3"
else:
    sys.path[:0] = ["/run/spqr-deps", "/run/spqr-lib"]
    from mcp import Client, StdioServerParameters
    async def run():
        settings = dict(value.split("=", 1) for value in sys.argv[1:]
                        if value.startswith("mcp_servers.spqr-bridge."))
        params = StdioServerParameters(command=json.loads(settings["mcp_servers.spqr-bridge.command"]),
                                       args=json.loads(settings["mcp_servers.spqr-bridge.args"]),
                                       env=dict(os.environ))
        async with Client(params, read_timeout_seconds=14) as mcp:
            started = await mcp.call_tool("start_task", {
                "agent_id": "codex", "task": str(level + 1), "workspace": os.getcwd()})
            assert not started.is_error, started
            child = started.structured_content
            assert child["level"] == level + 1, child
            while True:
                got = await mcp.call_tool("get_task", {"task_id": child["task_id"], "wait_seconds": 5})
                assert not got.is_error, got
                if got.structured_content["terminal"]:
                    assert got.structured_content["state"] == "succeeded", got
                    return f"level {level} -> " + got.structured_content["result_text"]

    result = asyncio.run(run())

print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": result}}))
print(json.dumps({"type": "turn.completed"}))
""")
    binary.chmod(0o700)
    data["agents"]["codex"]["binary"] = str(binary)
    control = tmp / "control"
    control.mkdir(mode=0o700)
    registry = write_registry(tmp / "registry.toml", registry_text(ws))
    fd = os.open(tmp, os.O_RDONLY | os.O_DIRECTORY)
    try:
        path = Path(f"/proc/self/fd/{fd}/control/bridge.sock")
        owner = SharedOwner(BridgeConfig.model_validate(data), registry, path)
        try:
            await owner.__aenter__()
        except PermissionError as exc:
            pytest.skip(f"execution sandbox denied Unix socket bind: {exc}")
        try:
            row = result(await owner.dispatch(dict(
                token=TOKENS["caesar"], tool="start_task", principal_id="caesar",
                arguments={"agent_id": "codex", "task": "1", "workspace": str(ws)})))
            outcome = await owner.sup.wait(row["task_id"], 35)
            stderr = outcome["stderr_tail"] or ""
            if any(marker in stderr for marker in ("No permissions to create", "Creating new namespace failed",
                                                   "Landlock ABI 9 required")):
                pytest.skip(stderr)
            assert outcome["state"] == "succeeded", outcome
            assert outcome["result_text"] == "level 1 -> level 2 -> level 3"
        finally:
            await owner.__aexit__(None, None, None)
    finally:
        os.close(fd)


async def test_confinement_unavailable_never_starts_backend(make_owner, monkeypatch):
    from spqr_bridge import confinement
    from spqr_bridge.procs import run_group

    owner, ws, _, _ = make_owner(delegation_max_level=1)
    monkeypatch.setattr(supervisor, "run_group", run_group)
    monkeypatch.setattr(confinement, "BWRAP", ws / "nonexistent-bubblewrap")
    binary = owner.cfg.agents["codex"].binary
    binary.write_text(f"#!/bin/sh\n: > '{ws / 'unconfined-start'}'\n")
    tid = result(await root_call(owner, ws, grant_id="work", access="write"))["task_id"]
    assert (await owner.sup.wait(tid, 2))["error"].startswith("spawn_failed:")
    assert not (ws / "unconfined-start").exists()


async def test_tree_failure_streak_counts_children_across_workspaces(make_owner):
    owner, ws, workers, _ = make_owner()
    root_id = result(await root_call(owner, ws, grant_id="work"))["task_id"]
    root = await worker_for(workers, root_id)
    for n, path in enumerate((ws / "left", ws, ws / "right")):
        child_id = result(await child_call(owner, root_id, root.token, path))["task_id"]
        worker = await worker_for(workers, child_id)
        worker.finish(ProcResult("exited", 1, stdout=(
            '{"type":"error","message":"failure %d"}\n' % n).encode()))
        assert (await owner.sup.wait(child_id, 1))["state"] == "failed"
    error(await child_call(owner, root_id, root.token, ws, agent_id="claude"), "retry_cap_reached")


async def test_queue_limit_refuses_child_without_waiting(make_owner):
    owner, ws, workers, _ = make_owner(max_pending=1)
    root_id = result(await root_call(owner, ws, grant_id="work", access="write"))["task_id"]
    root = await worker_for(workers, root_id)
    error(await child_call(owner, root_id, root.token, ws, access="write"), "queue_full")
    root.finish()
    assert (await owner.sup.wait(root_id, 1))["state"] == "succeeded"


async def test_all_seven_slots_can_use_long_write_grants_but_need_grant_id(make_owner):
    from datetime import datetime, timedelta, timezone

    from spqr_bridge.registry import MAX_GRANT_LIFETIME

    owner, ws, _, _ = make_owner()
    issued_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    slots = {f"slot-{n}": f"fixture-token-for-slot-{n}" for n in range(7)}
    registry = registry_text(
        ws,
        principals={slot: {"token_sha256": [hashlib.sha256(token.encode()).hexdigest()]}
                    for slot, token in slots.items()},
        grants={
            slot: {"principal": slot, "access": "write", "issued_at": issued_at.isoformat(),
                   "expires_at": (issued_at + MAX_GRANT_LIFETIME).isoformat()}
            for slot in slots
        },
    )
    write_registry(owner.registry, registry)
    for slot, token in slots.items():
        request = dict(token=token, principal_id=slot, tool="start_task",
                       arguments=dict(agent_id="codex", task="write", workspace=str(ws), access="write"))
        error(await owner.dispatch(request), "access_denied")
        request["arguments"]["grant_id"] = slot
        assert result(await owner.dispatch(request))["access"] == "write"
    assert MAX_GRANT_LIFETIME == timedelta(days=3650)
