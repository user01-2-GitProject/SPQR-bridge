"""Backend adapters: fixed native argv per CLI plus output parsing.

Callers never supply argv, env, model or provider. The prompt always travels on stdin,
so task text beginning with "-" or "@" is never interpreted as a flag or file reference.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

from .confinement import MCP_NAME, OMP_OVERLAY, confinement_argv, mcp_argv
from .config import AgentConfig
from .envpolicy import JOB_TOKEN, scrub

CLAUDE_READ_TOOLS = "Read,Grep,Glob"
CLAUDE_WRITE_TOOLS = "Read,Grep,Glob,Edit,Write"
OMP_READ_TOOLS = "read,bash,grep,glob,todo"
OMP_WRITE_TOOLS = OMP_READ_TOOLS + ",edit,write,ast_edit"
PI_READ_TOOLS = "read,grep,find,ls"
EMPTY_MCP = '{"mcpServers":{}}'

USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
              "cached_input_tokens", "reasoning_output_tokens", "total_cost_usd", "num_turns", "duration_ms",
              "duration_api_ms")
CLAUDE_TOP_METRICS = ("total_cost_usd", "num_turns", "duration_ms", "duration_api_ms")
MAX_DENIALS = 20
DENIAL_EXCERPT_CHARS = 200

# Flags each adapter relies on. `doctor` reports which ones the installed help text does not
# advertise; that is informational only (Claude hides --max-turns from --help yet accepts it).
REQUIRED_FLAGS = {
    "claude": ["--restricted", "--strict-mcp-config", "--mcp-config", "--tools", "--allowedTools",
               "--permission-mode", "--permission-prompts", "--no-session-persistence",
               "--max-turns", "--output-format"],
    "codex": ["--json", "--ephemeral", "--ignore-user-config", "--sandbox", "--skip-git-repo-check"],
    "omp": ["--mode"],
    "command": [],
    "hermes": ["--query-file", "--oneshot", "--format"],
    "gemini": ["--prompt", "--approval-mode", "--output-format", "--skip-trust"],
    "droid": ["--output-format"],
    "pi": ["--print", "--mode", "--no-session", "--tools"],
}
def expected_flags(agent: AgentConfig) -> list[str]:
    flags = list(REQUIRED_FLAGS[agent.adapter])
    if agent.adapter == "claude" and agent.max_budget_usd is not None:
        flags.append("--max-budget-usd")
    return flags


HELP_ARGV = {"claude": ["--help"], "codex": ["exec", "--help"], "omp": ["--help"],
             "command": ["--help"], "hermes": ["chat", "--help"], "gemini": ["--help"],
             "droid": ["exec", "--help"], "pi": ["--help"]}


@dataclass(frozen=True)
class Invocation:
    argv: list[str]
    stdin: bytes


@dataclass(frozen=True)
class ParseResult:
    ok: bool
    text: str
    error: str | None
    session_id: str | None = None
    usage: dict = field(default_factory=dict)
    denials: dict | None = None


def compose_prompt(task: str, context: str | None) -> bytes:
    prompt = task
    if context:
        prompt += "\n\n--- Context supplied by the delegating agent ---\n" + context
    return prompt.encode("utf-8")


OMP_SCRATCH = ("agent/sessions", "logs", "run", "cache")
OMP_READONLY = ("config.yml", "extensions", "memories", "skill-descriptions.db")


def omp_sandbox_argv(agent: AgentConfig, workspace: Path, access: str) -> list[str]:
    """bwrap prefix: whole filesystem read-only, private /tmp, omp's state read-only with
    throwaway scratch dirs, hidden secret dirs, and the job workspace bound from the pinned
    cwd (".", which the supervisor sets to /proc/self/fd/N), writable only for write jobs."""
    omp_home = Path.home() / ".omp"
    a = [str(agent.sandbox), "--die-with-parent", "--new-session",
         "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
         "--setenv", "TMPDIR", "/tmp"]
    if omp_home.is_dir():
        a += ["--ro-bind", str(omp_home), str(omp_home)]
        agent_dir = omp_home / "agent"
        if agent_dir.is_dir():
            # omp refreshes OAuth logins into agent/agent.db (SQLite, which needs its directory
            # writable for -wal/-shm files). Its config and extensions stay read-only so a job
            # cannot change how omp behaves outside the sandbox.
            a += ["--bind", str(agent_dir), str(agent_dir)]
            for ro in OMP_READONLY:
                if (agent_dir / ro).exists():
                    a += ["--ro-bind", str(agent_dir / ro), str(agent_dir / ro)]
        for sub in OMP_SCRATCH:
            if (omp_home / sub).is_dir():
                a += ["--tmpfs", str(omp_home / sub)]
    for h in agent.sandbox_hide:
        a += ["--tmpfs", str(h)]
    a += ["--bind" if access == "write" else "--ro-bind", ".", str(workspace),
          "--chdir", str(workspace), "--"]
    return a


def build_invocation(agent: AgentConfig, task: str, context: str | None, workspace: Path,
                     access: str, *, delegation: bool = False, bridge_socket: Path | None = None,
                     protected: tuple[Path, ...] = ()) -> Invocation:
    if access not in ("read_only", "write"):
        raise ValueError("access must be read_only or write")
    if access == "write" and not agent.allow_write:
        raise ValueError("write access is not permitted for this agent by server policy")
    if bridge_socket is not None and (not delegation or agent.adapter not in ("codex", "omp")):
        raise ValueError("this adapter has no delegation connection")
    b = str(agent.binary)
    stdin = compose_prompt(task, context)
    if agent.adapter == "claude":
        tools = CLAUDE_WRITE_TOOLS if access == "write" else CLAUDE_READ_TOOLS
        argv = [b, "-p", "--output-format", "json", "--restricted",
                "--strict-mcp-config", "--mcp-config", EMPTY_MCP,
                "--tools", tools, "--allowedTools", tools,
                "--permission-mode", "acceptEdits" if access == "write" else "dontAsk",
                "--permission-prompts", "none",
                "--no-session-persistence", "--max-turns", str(agent.max_turns)]
        if agent.max_budget_usd is not None:
            argv += ["--max-budget-usd", f"{agent.max_budget_usd:g}"]
    elif agent.adapter == "codex":
        argv = [b, "exec", "--json", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check",
                "--sandbox", "workspace-write" if access == "write" else "read-only",
                "-C", str(workspace), "-"]
        if bridge_socket is not None:
            command, *args = mcp_argv()
            server = f"mcp_servers.{MCP_NAME}"
            argv[-1:-1] = ["-c", f"{server}.command={json.dumps(command)}",
                           "-c", f"{server}.args={json.dumps(args)}",
                           "-c", f"{server}.env_vars={json.dumps([JOB_TOKEN])}"]
    elif agent.adapter == "omp":
        if access == "write" and agent.sandbox is None:
            raise ValueError("omp has no enforced file restriction; write is unsupported")
        # text mode prints only the final answer; json mode streams every thinking delta and
        # blew through max_output_bytes on long jobs.
        argv = [b, "-p", "--mode", "text"]
        if agent.model:
            argv += ["--model", agent.model]
        if access == "write":
            argv += ["--approval-mode", "yolo"]  # the sandbox, not omp's prompts, is the boundary
        if delegation:
            argv += ["--config", OMP_OVERLAY, "--no-session", "--no-extensions", "--no-skills"]
            if bridge_socket is None:
                argv += ["--no-tools"]
            else:
                # --only-mcp filters server discovery. --no-tools would suppress the job server.
                argv += ["--only-mcp", MCP_NAME]
            argv += ["--tools", OMP_WRITE_TOOLS if access == "write" else OMP_READ_TOOLS]
        elif agent.sandbox is not None:
            argv = omp_sandbox_argv(agent, workspace, access) + argv
    elif agent.adapter == "command":
        if access == "write":
            raise ValueError("command write access is unsupported")
        argv = [b, *agent.argv]
    elif agent.adapter == "hermes":
        argv = [b, *( ["--profile", agent.profile] if agent.profile else []),
                "chat", "--oneshot", "--query-file", "-", "--format", "stream-json", "--source", "tool"]
    elif agent.adapter == "gemini":
        argv = [b, "-p", "", "--approval-mode", "plan", "--output-format", "json", "--skip-trust"]
    elif agent.adapter == "droid":
        argv = [b, "exec", "-o", "json"]
    elif agent.adapter == "pi":
        argv = [b, "--print", "--mode", "json", "--no-session", "--tools", PI_READ_TOOLS]
    else:  # pragma: no cover - config validation prevents this
        raise ValueError("unknown adapter")
    if delegation and agent.adapter != "command":
        argv[0] = "/run/spqr-bin/" + agent.binary.name
        argv = confinement_argv(agent, workspace, access, bridge_socket, protected) + argv
    return Invocation(argv=argv, stdin=stdin)


def _json_lines(out: bytes) -> list[dict]:
    objs = []
    for line in out.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if isinstance(o, dict):
            objs.append(o)
    return objs


def normalize_usage(raw: object, extra: dict | None = None) -> dict:
    """Whitelisted finite numeric metrics only, so the stored JSON is always small and valid."""
    src = dict(raw) if isinstance(raw, dict) else {}
    kept = {k: v for k, v in {**src, **(extra or {})}.items()
            if k in USAGE_KEYS and isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)}
    omitted = sum(1 for k in src if k not in kept)
    if omitted:
        kept["omitted_fields"] = omitted
    return kept


def _denials(raw: object) -> dict | None:
    """Bounded, scrubbed summary of Claude's permission_denials (visible even when the run succeeded)."""
    if not isinstance(raw, list) or not raw:
        return None
    items = []
    for d in raw[:MAX_DENIALS]:
        if isinstance(d, dict):
            name = d.get("tool_name")
            excerpt = json.dumps(d.get("tool_input"), default=str)[:DENIAL_EXCERPT_CHARS]
            items.append({"tool_name": name[:64] if isinstance(name, str) else "?", "input_excerpt": scrub(excerpt)})
    return {"count": len(raw), "items": items, "truncated": len(raw) > len(items)}


def _sid(v: object) -> tuple[str | None, bool]:
    if v is None:
        return None, True
    return (v[:128], True) if isinstance(v, str) else (None, False)


def _parse_claude(out: bytes) -> ParseResult:
    try:
        o = json.loads(out.decode("utf-8", "replace"))
    except ValueError:
        objs = _json_lines(out)  # stream-json style fallback: use the final result object
        o = next((x for x in reversed(objs) if x.get("type") == "result"), None)
    if not isinstance(o, dict) or o.get("type") != "result":
        return ParseResult(False, "", "malformed_output: no Claude result envelope")
    usage = normalize_usage(o.get("usage"), {k: o[k] for k in CLAUDE_TOP_METRICS if k in o})
    denials = _denials(o.get("permission_denials"))
    sid, sid_ok = _sid(o.get("session_id"))
    text = o.get("result") if isinstance(o.get("result"), str) else ""
    if not sid_ok:
        return ParseResult(False, "", "malformed_output: session_id is not a string", None, usage, denials)
    subtype = o.get("subtype")
    if o.get("is_error") is not False or subtype != "success":
        detail = subtype[:64] if isinstance(subtype, str) else "is_error"
        if subtype == "success" and text.strip():
            # Claude reports CLI-level failures (expired login, bad flags) as subtype "success"
            # with is_error true; the reason is only in the result text.
            detail = text.strip().splitlines()[0][:200]
        return ParseResult(False, text, f"backend_error: {detail}", sid, usage, denials)
    if not text.strip():
        return ParseResult(False, "", "malformed_output: empty or missing result text", sid, usage, denials)
    return ParseResult(True, text, None, sid, usage, denials)


def _parse_codex(out: bytes) -> ParseResult:
    objs = _json_lines(out)
    if not objs:
        return ParseResult(False, "", "malformed_output: no JSON events")
    sid, text, usage, err, completed, sid_ok = None, "", {}, None, False, True
    for o in objs:
        t = o.get("type")
        if t == "thread.started":
            sid, sid_ok = _sid(o.get("thread_id"))
        elif t == "item.completed" and isinstance(o.get("item"), dict):
            item = o["item"]
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                text = item["text"]
        elif t == "turn.completed":
            completed = True
            usage = normalize_usage(o.get("usage"))
        elif t in ("turn.failed", "error"):
            e = o.get("error")
            err = (e.get("message") if isinstance(e, dict) else None) or o.get("message") or t
    if err:  # any failure event wins over a completed turn
        return ParseResult(False, text, f"backend_error: {str(err)[:500]}", sid, usage)
    if not sid_ok:
        return ParseResult(False, "", "malformed_output: thread_id is not a string", None, usage)
    if not completed:
        return ParseResult(False, "", "malformed_output: no turn.completed event", sid, usage)
    if not text:
        return ParseResult(False, "", "malformed_output: no agent message", sid, usage)
    return ParseResult(True, text, None, sid, usage)


def _parse_hermes(out: bytes) -> ParseResult:
    objs = _json_lines(out)
    if not objs:
        return ParseResult(False, "", "malformed_output: no JSON events")
    sid, text, result, sid_ok = None, "", None, True
    for o in objs:
        t = o.get("type")
        if t == "system" and o.get("subtype") == "init":
            sid, sid_ok = _sid(o.get("session_id"))
        elif t == "text" and isinstance(o.get("text"), str):
            text += o["text"]
        elif t == "result":
            result = o
            if sid is None:
                sid, sid_ok = _sid(o.get("session_id"))
    usage = normalize_usage((result or {}).get("tokens"))
    if not sid_ok:
        return ParseResult(False, "", "malformed_output: session_id is not a string", None, usage)
    if result is None:
        return ParseResult(False, text, "malformed_output: no result event", sid, usage)
    if result.get("error"):
        return ParseResult(False, text, f"backend_error: {str(result['error'])[:500]}", sid, usage)
    if result.get("exit_code") != 0:
        return ParseResult(False, text, f"backend_error: result exit_code {result.get('exit_code')}", sid, usage)
    if not text.strip():
        return ParseResult(False, "", "malformed_output: empty or missing result text", sid, usage)
    return ParseResult(True, text, None, sid, usage)


def _parse_gemini(out: bytes) -> ParseResult:
    try:
        result = json.loads(out.decode("utf-8", "replace"))
    except ValueError:
        return ParseResult(False, "", "malformed_output: output is not one JSON document")
    if not isinstance(result, dict):
        return ParseResult(False, "", "malformed_output: no result object")
    sid, sid_ok = _sid(result.get("session_id"))
    usage = normalize_usage(result.get("stats"))
    if not sid_ok:
        return ParseResult(False, "", "malformed_output: session_id is not a string", None, usage)
    if result.get("error"):
        error = result["error"]
        message = error.get("message") if isinstance(error, dict) else error
        return ParseResult(False, "", f"backend_error: {str(message)[:500]}", sid, usage)
    text = result.get("response")
    if not isinstance(text, str) or not text.strip():
        return ParseResult(False, "", "malformed_output: empty or missing response", sid, usage)
    return ParseResult(True, text, None, sid, usage)


def _parse_pi(out: bytes) -> ParseResult:
    objs = _json_lines(out)
    if not objs:
        return ParseResult(False, "", "malformed_output: no JSON events")
    sid, text, settled, error, sid_ok = None, "", False, None, True
    for o in objs:
        t = o.get("type")
        if t == "session":
            sid, sid_ok = _sid(o.get("id"))
        elif t == "message_end" and isinstance(o.get("message"), dict):
            message = o["message"]
            if message.get("role") == "assistant":
                content = message.get("content")
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    text = "".join(p.get("text", "") for p in content
                                   if isinstance(p, dict) and p.get("type") == "text")
        elif t in ("agent_end", "agent_settled"):
            settled = True
        elif t == "auto_retry_end" and o.get("finalError"):
            error = o["finalError"]
    if error:
        return ParseResult(False, text, f"backend_error: {str(error)[:500]}", sid)
    if not sid_ok:
        return ParseResult(False, "", "malformed_output: session id is not a string")
    if not settled:
        return ParseResult(False, text, "malformed_output: no agent_end event", sid)
    if not text.strip():
        return ParseResult(False, "", "malformed_output: no assistant message", sid)
    return ParseResult(True, text, None, sid)


def _omp_text(message: object) -> str:
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return ""
    parts = message.get("content")
    if not isinstance(parts, list):
        return ""
    return "".join(p["text"] for p in parts if isinstance(p, dict) and p.get("type") == "text"
                   and isinstance(p.get("text"), str))


def _parse_omp(out: bytes) -> ParseResult:
    # OMP v18 event stream, observed live 2026-10-22: session, ..., message_end, turn_end, agent_end.
    # agent_end carries the whole conversation; its last assistant message is the answer.
    objs = _json_lines(out)
    sid = next((o["id"] for o in objs if o.get("type") == "session" and isinstance(o.get("id"), str)), None)
    end = next((o for o in reversed(objs) if o.get("type") == "agent_end"), None)
    if end is not None:
        messages = end.get("messages") if isinstance(end.get("messages"), list) else []
        text = next((t for t in (_omp_text(m) for m in reversed(messages)) if t.strip()), "")
        if text.strip():
            return ParseResult(True, text, None, sid, {})
        return ParseResult(False, "", "malformed_output: agent_end without assistant text", sid, {})
    # Older or unknown output: best effort, and it does not prove the turn completed.
    for o in reversed(objs):
        for k in ("result", "text", "content"):
            if isinstance(o.get(k), str) and o[k]:
                return ParseResult(True, o[k], None, o.get("session_id"), {})
    raw = out.decode("utf-8", "replace").strip()
    if raw:
        return ParseResult(True, raw, None)
    return ParseResult(False, "", "malformed_output: empty output")


def _parse_omp_any(out: bytes) -> ParseResult:
    """omp now runs in text mode (final answer only); keep reading the old JSON event stream."""
    first = out.lstrip()[:1]
    if first == b"{":
        try:
            if isinstance(json.loads(out.lstrip().split(b"\n", 1)[0]).get("type"), str):
                return _parse_omp(out)
        except ValueError:
            pass
    return _parse_text(out)


# Phrases backends use when an account's usage window/quota is spent. Matched only on runs the
# backend itself reported as failed, never on a successful answer. Best effort: unrecognised
# exhaustion stays `failed`. (Unrelated to USAGE_KEYS above, which are token counts.)
USAGE_EXHAUSTED = re.compile(
    r"usage limit|hit your (?:usage )?limit|usage_limit_reached|out of (?:extra )?usage|"
    r"quota (?:exceeded|exhausted|reached)|insufficient_quota|weekly limit", re.IGNORECASE)


def is_usage_exhausted(pr: "ParseResult", stderr_tail: str | None) -> bool:
    if pr.ok:
        return False
    return any(USAGE_EXHAUSTED.search(t) for t in (pr.error, pr.text, stderr_tail) if t)


def _parse_text(out: bytes) -> ParseResult:
    text = out.decode("utf-8", "replace").strip()
    return ParseResult(True, text, None) if text else ParseResult(False, "", "malformed_output: empty output")


def parse_output(adapter: str, out: bytes, returncode: int) -> ParseResult:
    r = {"claude": _parse_claude, "codex": _parse_codex, "omp": _parse_omp_any,
         "command": _parse_text, "hermes": _parse_hermes, "gemini": _parse_gemini,
         "droid": _parse_claude, "pi": _parse_pi}[adapter](out)
    if returncode != 0:
        detail = r.error or "backend reported no error detail"
        return ParseResult(False, r.text, f"exit {returncode}: {detail}", r.session_id, r.usage, r.denials)
    return r
