"""omp natives are unpacked outside the sandbox once per omp binary (see natives.py)."""

import os
from pathlib import Path

import pytest

from spqr_bridge.config import AgentConfig, load_config
from spqr_bridge.natives import OmpNatives, natives_key
from spqr_bridge.store import Store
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
    bwrap = _exe(tmp_path / "bwrap", 'while [ "$1" != "--" ]; do shift; done\nshift\nexec "$@"\n')
    omp = _exe(tmp_path / "omp", 'if [ "$1" = "--help" ]; then echo prepare >> "$FAKE_OMP_LOG"; exit 0; fi\n'
                                 'echo job >> "$FAKE_OMP_LOG"\ncat >/dev/null\necho "answer"\n')
    cfg = tmp_path / "bridge.toml"
    cfg.write_text("\n".join([
        "[server]", f'state_dir = "{tmp_path / "state"}"', f'allowed_roots = ["{ws}"]',
        "max_concurrency = 1", "default_timeout_seconds = 30", "max_timeout_seconds = 60", "kill_grace_seconds = 1",
        "", "[agents.puq]", 'adapter = "omp"', f'binary = "{omp}"', "enabled = true",
        f'sandbox = "{bwrap}"', 'env_passthrough = ["FAKE_OMP_LOG"]', ""]))
    return load_config(cfg), ws, log


async def test_supervisor_prepares_before_the_first_sandboxed_omp_job_only(omp_bridge):
    cfg, ws, log = omp_bridge
    sup = Supervisor(cfg, Store(cfg.server.state_dir))
    try:
        for n in range(2):
            r = await sup.start("puq", f"task {n}", None, str(ws), "read_only")
            j = await sup.wait(r["task_id"], 20)
            assert j["state"] == "succeeded", j
    finally:
        await sup.shutdown()
    assert log.read_text().split() == ["prepare", "job", "job"]
