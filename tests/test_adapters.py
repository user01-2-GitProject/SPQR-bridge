"""Slice 2: native argv generation and backend output parsing (no live models)."""

import subprocess
import sys
from pathlib import Path

import pytest

from spqr_bridge.adapters import HELP_ARGV, REQUIRED_FLAGS, ParseResult, build_invocation, parse_output
from spqr_bridge.config import ADAPTERS, AgentConfig
from spqr_bridge.envpolicy import scrub

FIXTURE = Path(__file__).parent / "fixtures" / "fake_agent.py"
ALL = list(ADAPTERS)
WS = Path("/w/s")
INJECT = "--dangerously-skip-permissions @/etc/passwd $(rm -rf ~) ; echo pwned"


def agent(adapter, **kw):
    return AgentConfig(adapter=adapter, binary=Path(f"/opt/{adapter}"), enabled=True, **kw)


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


def test_omp_argv_read_only_only():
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


# --- parsing ---------------------------------------------------------------


def test_parse_claude_success():
    out = b'{"type":"result","subtype":"success","is_error":false,"result":"hello","session_id":"s1","total_cost_usd":0.01,"usage":{"input_tokens":3}}'
    r = parse_output("claude", out, 0)
    assert r == ParseResult(ok=True, text="hello", error=None, session_id="s1", usage={"input_tokens": 3, "total_cost_usd": 0.01})


def test_parse_claude_semantic_error():
    out = b'{"type":"result","subtype":"error_max_turns","is_error":true,"result":"","session_id":"s1"}'
    r = parse_output("claude", out, 0)
    assert not r.ok and "error_max_turns" in r.error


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


# --- worker adapters: hermes, gemini, droid, pi -----------------------------


@pytest.mark.parametrize("bad", ["-z", "--profile", ""])
def test_hermes_profile_cannot_arrive_as_a_flag(bad):
    with pytest.raises(ValueError, match="profile must be a name"):
        agent("hermes", profile=bad)


def test_hermes_argv_prompt_on_stdin_with_profile():
    a = build_invocation(agent("hermes", profile="worker"), "x", None, WS, "read_only").argv
    assert a[:3] == ["/opt/hermes", "--profile", "worker"]
    assert a[3] == "chat"
    assert a[a.index("--query-file") + 1] == "-"  # '-' = stdin
    assert a[a.index("--format") + 1] == "stream-json"
    assert "--oneshot" in a
    assert build_invocation(agent("hermes"), "x", None, WS, "read_only").argv[1] == "chat"


def test_gemini_argv_plan_mode_read_only():
    a = build_invocation(agent("gemini"), "x", None, WS, "read_only").argv
    assert a[0] == "/opt/gemini"
    assert a[a.index("--approval-mode") + 1] == "plan"
    assert a[a.index("--output-format") + 1] == "json"
    assert "--skip-trust" in a
    assert a[a.index("-p") + 1] == ""  # the prompt arrives on stdin only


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
    from spqr_bridge.server import CAPABILITIES, LIMITATIONS

    assert set(ALL) == set(REQUIRED_FLAGS) == set(HELP_ARGV) == set(CAPABILITIES) == set(LIMITATIONS)
    for adapter in ALL:
        assert HELP_ARGV[adapter] and REQUIRED_FLAGS[adapter]
        build_invocation(agent(adapter), "x", None, WS, "read_only")


# --- FAKE fixture round trips (real local process, no model) ---------------


def run_fixture(adapter, first_line="FAKE_MODE=echo"):
    kw = {"profile": "worker"} if adapter == "hermes" else {}
    inv = build_invocation(agent(adapter, **kw), first_line + " ", None, WS, "read_only")
    p = subprocess.run([sys.executable, str(FIXTURE), *inv.argv[1:]], input=inv.stdin,
                       capture_output=True, timeout=30, check=False)
    return parse_output(adapter, p.stdout, p.returncode)


@pytest.mark.parametrize("adapter", ["hermes", "gemini", "droid", "pi"])
def test_fake_fixture_success_for_worker_adapter(adapter):
    r = run_fixture(adapter)
    assert r.ok and "fake_agent" in r.text and r.session_id == "fake-session"


@pytest.mark.parametrize("adapter", ["hermes", "gemini", "droid", "pi"])
def test_fake_fixture_failure_for_worker_adapter(adapter):
    r = run_fixture(adapter, "FAKE_MODE=semantic")
    assert not r.ok and (r.error or "").startswith("backend_error")


# --- operator-chosen model, including a local one ---------------------------


def test_model_uses_the_documented_flag_form_per_adapter():
    omp = build_invocation(agent("omp", model="ollama/qwen2.5-coder:7b"), "x", None, WS, "read_only").argv
    assert omp[-1] == "--model=ollama/qwen2.5-coder:7b"  # omp --help prints --model=<value>
    for adapter in ("droid", "hermes"):
        a = build_invocation(agent(adapter, model="local/model"), "x", None, WS, "read_only").argv
        assert a[-2:] == ["-m", "local/model"]
    assert "chat" in build_invocation(agent("hermes", model="m"), "x", None, WS, "read_only").argv


def test_model_keeps_the_prompt_on_stdin():
    inv = build_invocation(agent("omp", model="ollama/qwen"), INJECT, None, WS, "read_only")
    assert all(INJECT not in x and "pwned" not in x for x in inv.argv)
    assert INJECT in inv.stdin.decode()


def test_model_is_absent_when_unset():
    assert not any(x.startswith("--model") or x == "-m"
                   for a in ALL for x in build_invocation(agent(a, **{"profile": "w"} if a == "hermes" else {}),
                                                          "x", None, WS, "read_only").argv)


@pytest.mark.parametrize("adapter", ["claude", "codex", "gemini", "pi"])
def test_model_refused_where_the_flag_is_unverified(adapter):
    with pytest.raises(ValueError, match="no verified model flag"):
        agent(adapter, model="ollama/qwen")


@pytest.mark.parametrize("bad", ["--model=x", "-m", "", "a b", "x" * 129, "/abs/path"])
def test_model_id_validated(bad):
    with pytest.raises(ValueError):
        agent("omp", model=bad)
