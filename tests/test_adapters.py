"""Slice 2: native argv generation and backend output parsing (no processes)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from spqr_bridge.adapters import (
    HELP_ARGV, REQUIRED_FLAGS, ParseResult, build_invocation, is_usage_exhausted, parse_output,
)
from spqr_bridge.confinement import confined_env
from spqr_bridge.config import ADAPTERS, AgentConfig
from spqr_bridge.envpolicy import scrub

WS = Path("/w/s")
INJECT = "--dangerously-skip-permissions @/etc/passwd $(rm -rf ~) ; echo pwned"
FIXTURE = Path(__file__).parent / "fixtures" / "fake_agent.py"
ALL = list(ADAPTERS)


def agent(adapter, **kw):
    return AgentConfig(adapter=adapter, binary=kw.pop("binary", Path(f"/opt/{adapter}")), enabled=True, **kw)


def test_claude_read_only_argv():
    inv = build_invocation(agent("claude", max_budget_usd=0.2, max_turns=3), "do x", None, WS, "read_only")
    a = inv.argv
    assert a[0] == "/opt/claude"
    assert a[a.index("--output-format") + 1] == "json"
    assert "-p" in a and "--restricted" in a and "--strict-mcp-config" in a
    assert a[a.index("--mcp-config") + 1] == '{"mcpServers":{}}'
    assert a[a.index("--tools") + 1] == "Read,Grep,Glob"
    assert a[a.index("--allowedTools") + 1] == "Read,Grep,Glob"
    assert a[a.index("--permission-mode") + 1] == "dontAsk"
    assert a[a.index("--permission-prompts") + 1] == "none"
    assert a[a.index("--max-turns") + 1] == "3"
    assert a[a.index("--max-budget-usd") + 1] == "0.2"
    assert "--no-session-persistence" in a
    assert not any("dangerously" in x or "bypass" in x.lower() for x in a)
    assert "Bash" not in ",".join(a)


def test_claude_write_argv_scoped_tools_no_bash():
    a = build_invocation(agent("claude", allow_write=True), "x", None, WS, "write").argv
    assert a[a.index("--tools") + 1] == "Read,Grep,Glob,Edit,Write"
    assert a[a.index("--permission-mode") + 1] == "acceptEdits"
    assert "Bash" not in ",".join(a)


def test_codex_argv_sandbox_modes():
    ro = build_invocation(agent("codex"), "x", None, WS, "read_only").argv
    assert ro[:2] == ["/opt/codex", "exec"]
    assert ro[ro.index("--sandbox") + 1] == "read-only"
    for f in ("--json", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check"):
        assert f in ro
    assert ro[ro.index("-C") + 1] == str(WS)
    assert ro[-1] == "-"  # prompt from stdin
    rw = build_invocation(agent("codex", allow_write=True), "x", None, WS, "write").argv
    assert rw[rw.index("--sandbox") + 1] == "workspace-write"
    assert not any("danger" in x for x in ro + rw)


def test_omp_argv_read_only_without_sandbox():
    inv = build_invocation(agent("omp"), "x", None, WS, "read_only")
    assert inv.argv[0] == "/opt/omp"
    with pytest.raises(ValueError):
        build_invocation(agent("omp"), "x", None, WS, "write")


@pytest.mark.parametrize("adapter", ["claude", "codex", "omp", "hermes", "gemini", "droid", "pi"])
def test_prompt_injection_stays_in_stdin(adapter):
    inv = build_invocation(agent(adapter), INJECT, "ctx --flag", WS, "read_only")
    assert all(INJECT not in x and "pwned" not in x for x in inv.argv)
    assert INJECT in inv.stdin.decode()
    assert "ctx --flag" in inv.stdin.decode()


def test_write_refused_when_policy_disallows():
    with pytest.raises(ValueError):
        build_invocation(agent("claude"), "x", None, WS, "write")


def test_hermes_argv_prompt_on_stdin_with_profile():
    a = build_invocation(agent("hermes", profile="worker"), "x", None, WS, "read_only").argv
    assert a[:3] == ["/opt/hermes", "--profile", "worker"]
    assert a[3] == "chat"
    assert a[a.index("--query-file") + 1] == "-"
    assert a[a.index("--format") + 1] == "stream-json"
    assert "--oneshot" in a


def test_gemini_argv_plan_mode_read_only():
    a = build_invocation(agent("gemini"), "x", None, WS, "read_only").argv
    assert a[a.index("--approval-mode") + 1] == "plan"
    assert a[a.index("--output-format") + 1] == "json"
    assert "--skip-trust" in a
    assert a[a.index("-p") + 1] == ""


def test_droid_argv_default_read_only():
    a = build_invocation(agent("droid"), "x", None, WS, "read_only").argv
    assert a[:2] == ["/opt/droid", "exec"]
    assert a[a.index("-o") + 1] == "json"
    assert not any(f in a for f in ("--auto", "--skip-permissions-unsafe"))


def test_pi_argv_tool_allowlist_and_no_session():
    a = build_invocation(agent("pi"), "x", None, WS, "read_only").argv
    assert a[a.index("--tools") + 1] == "read,grep,find,ls"
    assert "--print" in a and "--no-session" in a
    assert a[a.index("--mode") + 1] == "json"


@pytest.mark.parametrize("adapter", ["omp", "hermes", "gemini", "droid", "pi"])
def test_write_rejected_without_enforced_file_restriction(adapter):
    with pytest.raises(ValueError):
        AgentConfig(adapter=adapter, binary=Path(f"/opt/{adapter}"), allow_write=True)


def test_every_adapter_has_argv_help_and_list_agents_text():
    from spqr_bridge.capabilities import CAPABILITIES, LIMITATIONS

    assert set(ALL) == set(REQUIRED_FLAGS) - {"command"}
    assert set(ALL) == set(HELP_ARGV) - {"command"}
    assert set(ALL) == set(CAPABILITIES) - {"command"}
    assert set(ALL) == set(LIMITATIONS) - {"command"}
    for adapter in ALL:
        assert HELP_ARGV[adapter] and REQUIRED_FLAGS[adapter]
        build_invocation(agent(adapter), "x", None, WS, "read_only")


def run_fixture(adapter, first_line="FAKE_MODE=echo"):
    kw = {"profile": "worker"} if adapter == "hermes" else {}
    inv = build_invocation(agent(adapter, **kw), first_line + " ", None, WS, "read_only")
    process = subprocess.run([sys.executable, str(FIXTURE), *inv.argv[1:],], input=inv.stdin,
                             capture_output=True, timeout=30, check=False)
    return parse_output(adapter, process.stdout, process.returncode)


@pytest.mark.parametrize("adapter", ["hermes", "gemini", "droid", "pi"])
def test_fake_fixture_success_for_worker_adapter(adapter):
    result = run_fixture(adapter)
    assert result.ok and "fake_agent" in result.text and result.session_id == "fake-session"


@pytest.mark.parametrize("adapter", ["hermes", "gemini", "droid", "pi"])
def test_fake_fixture_failure_for_worker_adapter(adapter):
    result = run_fixture(adapter, "FAKE_MODE=semantic")
    assert not result.ok and (result.error or "").startswith("backend_error")


# --- parsing ---------------------------------------------------------------


def test_parse_claude_success():
    out = b'{"type":"result","subtype":"success","is_error":false,"result":"hello","session_id":"s1","total_cost_usd":0.01,"usage":{"input_tokens":3}}'
    r = parse_output("claude", out, 0)
    assert r == ParseResult(ok=True, text="hello", error=None, session_id="s1", usage={"input_tokens": 3, "total_cost_usd": 0.01})


def test_parse_claude_semantic_error():
    out = b'{"type":"result","subtype":"error_max_turns","is_error":true,"result":"","session_id":"s1"}'
    r = parse_output("claude", out, 0)
    assert not r.ok and "error_max_turns" in r.error


def test_parse_claude_error_reports_reason_not_success():
    out = b'{"type":"result","subtype":"success","is_error":true,"result":"Failed to authenticate: OAuth session expired","session_id":"s1"}'
    r = parse_output("claude", out, 1)
    assert not r.ok and r.error.endswith("backend_error: Failed to authenticate: OAuth session expired")


def test_parse_omp_event_stream_returns_final_answer():
    lines = [
        {"type": "session", "version": 3, "id": "sess-1", "cwd": "/w"},
        {"type": "message_end", "message": {"role": "user", "content": [{"type": "text", "text": "say pong"}]}},
        {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "pong"}},
        {"type": "agent_end", "messages": [
            {"role": "user", "content": [{"type": "text", "text": "say pong"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "pong", "textSignature": "x"}]}]},
    ]
    out = "\n".join(json.dumps(x) for x in lines).encode()
    r = parse_output("omp", out, 0)
    assert r.ok and r.text == "pong" and r.session_id == "sess-1"


def test_parse_omp_agent_end_without_answer_fails():
    out = json.dumps({"type": "agent_end", "messages": [{"role": "user", "content": []}]}).encode()
    r = parse_output("omp", out, 0)
    assert not r.ok and "agent_end" in r.error


@pytest.mark.parametrize("out", [b"", b"not json", b"[1,2]"])
def test_parse_claude_malformed(out):
    r = parse_output("claude", out, 0)
    assert not r.ok and r.error.startswith("malformed_output")


def test_parse_codex_jsonl():
    out = b"\n".join([
        b'{"type":"thread.started","thread_id":"t9"}',
        b"garbage line",
        b'{"type":"item.completed","item":{"type":"agent_message","text":"first"}}',
        b'{"type":"item.completed","item":{"type":"agent_message","text":"final answer"}}',
        b'{"type":"turn.completed","usage":{"input_tokens":5}}',
    ])
    r = parse_output("codex", out, 0)
    assert r.ok and r.text == "final answer" and r.session_id == "t9" and r.usage == {"input_tokens": 5}


def test_parse_codex_failure_event():
    out = b'{"type":"thread.started","thread_id":"t"}\n{"type":"turn.failed","error":{"message":"quota"}}'
    r = parse_output("codex", out, 0)
    assert not r.ok and "quota" in r.error


def test_parse_nonzero_exit_is_failure():
    out = b'{"type":"result","subtype":"success","is_error":false,"result":"hi"}'
    r = parse_output("claude", out, 2)
    assert not r.ok and "exit" in r.error


def test_scrub_secrets():
    s = scrub("auth failed for sk-ant-abcdefghijklmnop with Bearer abcdefghijk token=supersecretvalue")
    assert "abcdefghijklmnop" not in s and "supersecretvalue" not in s and "[REDACTED]" in s


def test_omp_write_config_needs_sandbox():
    with pytest.raises(ValueError):
        agent("omp", allow_write=True)
    with pytest.raises(ValueError):
        agent("codex", sandbox=Path("/usr/bin/bwrap"))
    with pytest.raises(ValueError):
        agent("omp", sandbox=Path("bwrap"))


def test_omp_sandboxed_argv(tmp_path):
    binary = tmp_path / "omp"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o700)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    a = agent("omp", allow_write=True, sandbox=Path("/usr/bin/bwrap"), model="google/gemini-flash",
              sandbox_hide=[Path("/home/u/.config/spqr")], binary=binary)
    w = build_invocation(a, INJECT, None, workspace, "write").argv
    assert w[0] == "/usr/bin/setpriv"
    assert "/usr/bin/pasta" in w
    assert not any(w[i:i + 2] == ["--ro-bind", "/"] for i in range(len(w) - 1))
    assert w[w.index(str(workspace)) - 2:w.index(str(workspace))] == ["--bind", "."]
    assert w[w.index("--chdir") + 1] == str(workspace)
    omp = w[w.index("/run/spqr-bin/omp", w.index("--chdir")):]
    assert omp[:4] == ["/run/spqr-bin/omp", "-p", "--mode", "text"]
    assert omp[omp.index("--model") + 1] == "google/gemini-flash"
    assert "--approval-mode" in omp
    assert "--no-tools" not in omp
    assert not any("/home/u/.config/spqr" in x for x in w)
    assert not any("pwned" in x for x in w)
    r = build_invocation(a, "x", None, workspace, "read_only").argv
    assert r[r.index(str(workspace)) - 2] == "--ro-bind"
    assert "--approval-mode" not in r


@pytest.mark.skipif(not Path("/usr/bin/bwrap").exists(), reason="bwrap not installed")
def test_omp_sandbox_blocks_writes_outside_workspace(tmp_path):
    import os, subprocess
    ws, outside, secret = tmp_path / "ws", tmp_path / "outside", tmp_path / "secret"
    ws.mkdir(); outside.mkdir(); secret.mkdir(); (secret / "tok").write_text("s")
    binary = tmp_path / "fake-omp"
    binary.write_text("#!/bin/sh\n" +
                      f"echo ok > in.txt; echo x > {outside}/out.txt; echo y > $HOME/.spqr-escape-test; "
                      f"ls {secret}; true\n")
    binary.chmod(0o700)
    a = agent("omp", allow_write=True, sandbox=Path("/usr/bin/bwrap"), binary=binary,
              local_network=True, sandbox_hide=[secret])
    for access in ("write", "read_only"):
        fd = os.open(ws, os.O_RDONLY | os.O_DIRECTORY)
        try:
            r = subprocess.run(build_invocation(a, "test", None, ws, access).argv,
                               capture_output=True, cwd=f"/proc/self/fd/{fd}",
                               env=confined_env(tmp_path, []), pass_fds=(fd,), text=True)
        finally:
            os.close(fd)
        assert r.returncode == 0, r.stderr
        assert (ws / "in.txt").exists() == (access == "write")
        assert "tok" not in r.stdout
        (ws / "in.txt").unlink(missing_ok=True)
    assert not (outside / "out.txt").exists()
    assert not (Path.home() / ".spqr-escape-test").exists()


def test_parse_omp_text_mode_returns_final_answer():
    r = parse_output("omp", b"Created hello.txt.\n{\"result\": \"not this\"}\n", 0)
    assert r.ok and r.text.startswith("Created hello.txt.") and "not this" in r.text
    assert not parse_output("omp", b"", 0).ok


def test_agy_quota_message_counts_as_usage_exhausted():
    stderr = "error: Individual quota reached. Please upgrade your subscription to increase your limits."
    assert is_usage_exhausted(ParseResult(ok=False, text="", error="exit 3"), stderr)
