"""Shared adapter capabilities and permission limitations for client discovery."""

CAPABILITIES = {
    "claude": "Claude Code agent loop via `claude -p --output-format json`. read_only: --restricted, tools "
              "Read/Grep/Glob, permission-mode dontAsk. write: adds Edit/Write with acceptEdits. Never Bash.",
    "codex": "Codex agent loop via `codex exec --json` with native sandbox read-only or workspace-write; "
             "--ephemeral, --ignore-user-config.",
    "omp": "Oh-My-Pi agent loop via `omp -p --mode text`.",
    "command": "Operator-configured executable and fixed argv, task on stdin, plain-text stdout.",
    "hermes": "Hermes profile worker via `hermes chat --oneshot --query-file - --format stream-json`.",
    "gemini": "Gemini CLI via plan mode and JSON output.",
    "droid": "Factory Droid via `droid exec -o json` at its default autonomy level.",
    "pi": "pi coding agent via JSON output with read, grep, find and ls tools.",
}
LIMITATIONS = {
    "claude": ["Enforcement is Claude Code's own permission/tool system; the workspace allowlist only sets cwd "
               "and is not an OS sandbox.", "Read tools may read files outside the workspace if Claude permits."],
    "codex": ["--ignore-user-config ignores ~/.codex/config.toml (model, profiles, MCP servers), so Codex uses its "
              "built-in default model.", "Live provider readiness not verified on this machine."],
    "omp": ["Without bubblewrap or daemon delegation, read_only is prompt-level. Write requires a configured sandbox.",
            "Confined delegation jobs get an access-specific built-in tool list. Eligible jobs also get only the "
            "spqr-bridge MCP server. Jobs at the depth limit use --no-tools with the built-in list and no MCP."],
    "command": ["No bridge-enforced filesystem confinement; read_only is policy, not an OS sandbox.",
                "Operator must configure native restrictions; write grants are unsupported.",
                "Exit zero and nonempty stdout do not independently prove task completion; no structured usage metrics."],
    "hermes": ["No enforced read-only mode; write is unsupported and Hermes is disabled by default."],
    "gemini": ["Plan mode is the CLI's read-only mode; write is unsupported.",
               "No ephemeral flag; runs may be recorded in local Gemini session history."],
    "droid": ["The CLI default autonomy level is the only restriction passed; write is unsupported.",
              "No per-tool allowlist or ephemeral flag is enforced by the bridge."],
    "pi": ["The bridge passes only read, grep, find and ls tools; write is unsupported.",
           "pi has no bridge-enforced OS sandbox or approval system."],
}
