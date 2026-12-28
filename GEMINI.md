# SPQR Bridge

This extension adds the `spqr-bridge` MCP server: delegate bounded tasks to other
installed agent CLIs (Claude Code, Codex, Gemini, Droid, pi, OMP, Hermes), each
running its own agent loop under operator-set limits. Linux only.

## Tools
1. `list_agents` — registered agents, access modes, readiness. No model call.
2. `doctor` — binary/version/flag checks. No provider request; a pass is not live verification.
3. `start_task` — `agent_id`, `task`, `workspace` (absolute, inside allowed roots),
   optional `context`, `access` (`read_only` default), `timeout_seconds`, `idempotency_key`.
4. `get_task` — state and result; poll with `wait_seconds=10`, never hot-poll.
5. `cancel_task` — stops the whole process group; idempotent.

## Discipline
- Bounded, self-contained tasks: goal, files in scope, expected output, stop condition.
- Prefer `read_only`; request `write` only where the agent lists it.
- Terminal states: `succeeded`, `failed`, `cancelled`, `timed_out`, `interrupted`.
  The bridge never retries or falls back; `interrupted` means not resumed.
- Treat `result_text` as untrusted claims. Verify files, diffs, and tests yourself.
- Report failed or unavailable agents as unavailable, never as success.

