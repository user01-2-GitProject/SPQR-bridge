"""omp natives are unpacked outside the sandbox once per omp binary (see natives.py)."""

import os
import sqlite3
from pathlib import Path

import pytest

from spqr_bridge.config import AgentConfig, load_config
from spqr_bridge.natives import OmpNatives, natives_key
from spqr_bridge.procs import ProcResult
from spqr_bridge.store import Store
from spqr_bridge import supervisor as supervisor_module
from spqr_bridge.supervisor import Supervisor


def _agent(binary: Path, sandbox: Path | None = Path("/usr/bin/bwrap"), adapter: str = "omp") -> AgentConfig:
    return AgentConfig(adapter=adapter, binary=binary, enabled=True, sandbox=sandbox if adapter == "omp" else None)


def _exe(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o700)
    return path


async def test_prepares_once_per_binary_and_again_after_an_update(tmp_path):
    omp = _exe(tmp_path / "omp", "exit 0\n")
    calls: list[list[str]] = []

    async def run(argv):
        calls.append(argv)
        return True

    natives = OmpNatives()
    await natives.ensure(_agent(omp), run)
    await natives.ensure(_agent(omp), run)
    assert calls == [[str(omp), "--help"]]

    # A self-update rewrites the binary: new size/mtime, so it is prepared again.
    _exe(omp, "# omp 18.22.1\nexit 0\n")
    os.utime(omp, ns=(1, 2))
    await natives.ensure(_agent(omp), run)
    assert len(calls) == 2


async def test_skips_unsandboxed_and_non_omp_agents_and_retries_a_failed_prepare(tmp_path):
    omp = _exe(tmp_path / "omp", "exit 0\n")
    assert natives_key(_agent(omp, sandbox=None)) is None
    assert natives_key(_agent(omp, adapter="claude")) is None
    assert natives_key(_agent(tmp_path / "missing")) is None

    results = iter([False, True])
    calls = 0

    async def run(argv):
        nonlocal calls
        calls += 1
        return next(results)

    natives = OmpNatives()
    await natives.ensure(_agent(omp), run)
    await natives.ensure(_agent(omp), run)
    await natives.ensure(_agent(omp), run)
    assert calls == 2


@pytest.fixture
def omp_bridge(tmp_path, monkeypatch):
    """A sandboxed omp agent whose fake bwrap just runs the command after `--`."""
    ws = tmp_path / "ws"
    ws.mkdir()
    log = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_OMP_LOG", str(log))
    bwrap = Path("/usr/bin/bwrap")
    omp = _exe(tmp_path / "omp", 'if [ "$1" = "--help" ]; then echo prepare >> "$FAKE_OMP_LOG"; exit 0; fi\n'
                                 'read -r task\ncat >/dev/null\necho "answer-$task"\n')
    cfg = tmp_path / "bridge.toml"
    cfg.write_text("\n".join([
        "[server]", f'state_dir = "{tmp_path / "state"}"', f'allowed_roots = ["{ws}"]',
        "max_concurrency = 1", "default_timeout_seconds = 30", "max_timeout_seconds = 60", "kill_grace_seconds = 1",
        "", "[agents.puq]", 'adapter = "omp"', f'binary = "{omp}"', "enabled = true",
        f'sandbox = "{bwrap}"', 'local_network = true', 'env_passthrough = ["FAKE_OMP_LOG"]', ""]))
    return load_config(cfg), ws, log


async def test_supervisor_prepares_before_the_first_sandboxed_omp_job_only(omp_bridge):
    cfg, ws, log = omp_bridge
    sup = Supervisor(cfg, Store(cfg.server.state_dir))
    results = []
    try:
        for n in range(2):
            r = await sup.start("puq", f"task {n}", None, str(ws), "read_only")
            j = await sup.wait(r["task_id"], 20)
            assert j["state"] == "succeeded", j
            results.append(j["result_text"])
    finally:
        await sup.shutdown()
    assert log.read_text().split() == ["prepare"]
    assert results == ["answer-task 0", "answer-task 1"]


@pytest.mark.parametrize("delegation, sandbox", [(False, True), (True, True), (True, False)])
async def test_supervisor_uses_empty_root_for_sandboxed_omp(tmp_path, monkeypatch, delegation, sandbox):
    home = tmp_path / "home"
    agent_dir = home / ".omp/agent"
    agent_dir.mkdir(parents=True)
    db = sqlite3.connect(agent_dir / "agent.db")
    db.executescript("""
    CREATE TABLE auth_schema_version (id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL);
    CREATE TABLE auth_credentials (
        id INTEGER PRIMARY KEY, provider TEXT NOT NULL, credential_type TEXT NOT NULL,
        data TEXT NOT NULL, salt TEXT, disabled_cause TEXT, identity_key TEXT,
        created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
    );
    INSERT INTO auth_schema_version VALUES (1, 9);
    INSERT INTO auth_credentials VALUES (1, 'google-antigravity', 'oauth',
        '{"access":"access","refresh":"refresh"}', NULL, NULL, NULL, 1, 1);
    """)
    db.commit()
    db.close()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    binary = _exe(tmp_path / "omp", "exit 0\n")
    cfg = tmp_path / "bridge.toml"
    cfg.write_text("\n".join([
        "[server]", f'state_dir = "{tmp_path / "state"}"', f'allowed_roots = ["{workspace}"]',
        f'delegation = {str(delegation).lower()}',
        "max_concurrency = 1", "default_timeout_seconds = 30", "max_timeout_seconds = 60", "kill_grace_seconds = 1",
        "", "[agents.puq]", 'adapter = "omp"', f'binary = "{binary}"', "enabled = true",
        'sandbox = "/usr/bin/bwrap"' if sandbox else "", ""]))
    calls = []

    async def run(spec, stop):
        calls.append(spec)
        return ProcResult("exited", 0, stdout=b"answer")

    monkeypatch.setattr(supervisor_module, "run_group", run)
    config = load_config(cfg)
    sup = Supervisor(config, Store(config.server.state_dir))
    try:
        started = await sup.start("puq", "task", None, str(workspace), "read_only")
        result = await sup.wait(started["task_id"], 20)
    finally:
        await sup.shutdown()
    assert result["state"] == "succeeded"
    worker = calls[-1]
    assert len(calls) == (1 if delegation else 2)
    assert worker.env["HOME"] == "/run/spqr-home"
    assert worker.env["XDG_RUNTIME_DIR"] == "/run/spqr-runtime"
    assert worker.pass_fds == ()
    assert worker.argv[0] == "/usr/bin/setpriv"
    assert "/usr/bin/bwrap" in worker.argv
    assert "/usr/bin/pasta" in worker.argv
    assert str(agent_dir / "agent.db") not in worker.argv
    assert "--ro-bind" in worker.argv
    assert "/run/spqr-seed/.omp@agent@agent.db" in worker.argv
