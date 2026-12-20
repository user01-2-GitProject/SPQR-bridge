<p align="center">
  <img src=".claude-plugin/icon.png" alt="SPQR Bridge" width="160">
</p>

# SPQR Bridge

A local MCP server that lets one agent delegate bounded tasks to other installed agent CLIs — Claude Code, Codex, Gemini, Droid, pi, OMP, Hermes — each running its own agent loop, under limits you set. The caller gets five tools: `list_agents`, `doctor`, `start_task`, `get_task`, `cancel_task`. Every job has an allowed workspace, an access mode (`read_only` or `write`), and a timeout. The bridge supervises the process; it never retries, never falls back to another agent, and never spends money on its own.

## Requirements

- **Linux only.** The bridge uses Linux `/proc`, POSIX process groups, and `fcntl`. Nothing is claimed for macOS or Windows.
- Python 3.12 or newer and [uv](https://docs.astral.sh/uv/).
- At least one supported agent CLI, installed and signed in. Each CLI keeps its own auth; the bridge stores no secrets and passes no API keys through.

## Install

### Claude Code plugin

Install SPQR Bridge from the Claude plugin directory, or load a local checkout for one session:

```sh
git clone https://github.com/user01-2-GitProject/SPQR-bridge.git
claude --plugin-dir /absolute/path/to/SPQR-bridge
```

The plugin manifest starts the server and bundles the `spqr-agent-delegation` skill.

### Claude Code, manual MCP add

```sh
git clone https://github.com/user01-2-GitProject/SPQR-bridge.git
claude mcp add spqr-bridge -- uv run --project /absolute/path/to/SPQR-bridge spqr-bridge --config /absolute/path/to/SPQR-bridge/config/bridge.local.toml
```

### Codex

```sh
git clone https://github.com/user01-2-GitProject/SPQR-bridge.git
codex mcp add spqr-bridge -- uv run --project /absolute/path/to/SPQR-bridge spqr-bridge --config /absolute/path/to/SPQR-bridge/config/bridge.local.toml
```

Start a new Codex session and run `/mcp` to confirm the server is connected.

The repo root is also a Codex/ChatGPT plugin package (`plugin.json`, `mcp.json`,
`.codex-plugin/plugin.json`, bundled skill) for the plugin directory's
desktop-only route.

### Gemini CLI extension

```sh
gemini extensions install https://github.com/user01-2-GitProject/SPQR-bridge
```

The root `gemini-extension.json` starts the same local server and loads
`GEMINI.md` as context. Restart Gemini CLI after installing.

### Any other MCP client

The server speaks MCP over stdio. Point your client at:

```sh
uv run --project /absolute/path/to/SPQR-bridge spqr-bridge --config /absolute/path/to/SPQR-bridge/config/bridge.local.toml
```

## First run and configuration

On first start, if the config file does not exist, the bridge creates it: agent CLIs found on your `PATH` are registered with absolute paths, writes are off for everyone, OMP and Hermes are registered but disabled (neither has an enforced read-only mode), Claude gets a $0.50 per-task budget cap, state lives in `~/.local/state/spqr-bridge`, and `allowed_roots` is your home directory. The generated file is yours — the bridge never overwrites it.

Then tighten it. Edit `config/bridge.local.toml` (git-ignored; `config/bridge.example.toml` documents every field):

- Set `allowed_roots` to the project directories you actually delegate. A task's `workspace` must be an existing directory inside one of them.
- Enable only the agents you use; delete or disable the rest.
- Leave `allow_write = false` until you have verified that agent's restricted edit mode yourself. Only Claude and Codex support `write` at all; config validation rejects it for the others.
- `env_passthrough` lists environment variable **names** to forward, never values. No secrets belong in this file.

Restart the client (or the server) after editing; config is loaded once at startup and validated strictly — unknown keys and relative paths are rejected.

## Tools

| Tool | Purpose |
|---|---|
| `list_agents` | Registered agents, access modes, binary presence, readiness. No model call. |
| `doctor` | Check binaries, versions, and advertised CLI flags. Never contacts a model or provider. |
| `start_task` | Queue a bounded task (`agent_id`, `task`, `workspace`, optional `context`, `access`, `timeout_seconds`, `idempotency_key`); returns a `task_id` immediately. |
| `get_task` | Task state and result; `wait_seconds` 0–10 to wait for completion instead of hot-polling. |
| `cancel_task` | Stop a queued or running task's whole process group. Idempotent. |

Terminal states: `succeeded`, `failed`, `cancelled`, `timed_out`, `interrupted`.

## Agents

| Agent | `read_only` enforcement | `write` |
|---|---|---|
| Claude Code | `--restricted`, Read/Grep/Glob only, no Bash | adds Edit/Write; off by default |
| Codex | native sandbox `read-only`, ephemeral, ignores your Codex config | sandbox `workspace-write`; off by default |
| Gemini | plan mode (the CLI's read-only mode) | not supported |
| Droid | the CLI's default autonomy level | not supported |
| pi | read/grep/find/ls tool allowlist | not supported |
| OMP | prompt-level only | not supported; disabled by default |
| Hermes | none | not supported; disabled by default |

## Pitfalls

- **Not an OS sandbox.** The bridge is a policy and supervision layer. File and tool enforcement comes from each CLI's own permission system; the workspace allowlist only sets the launch directory. A read-only agent may still read outside the workspace if its CLI permits it. Read [docs/SECURITY.md](docs/SECURITY.md) before enabling writes.
- **`doctor` passing is not live verification.** It checks binaries and scans `--help` text; it makes zero model requests, and a flag missing from help is not proof it is unsupported. Only a real task (or `scripts/live_smoke.sh`, which costs real money under the budget cap) proves an agent works end to end, sign-in included.
- **`interrupted` is not resumed.** It means the bridge restarted mid-job. The work did not continue; inspect the workspace before re-running. An abrupt crash can also leave agent processes running — the bridge does not kill persisted PIDs on restart.
- **Results are untrusted claims.** `result_text` is whatever the other agent said. Verify files, diffs, and tests yourself before acting on it.
- **No retries, no fallback, hard timeouts.** A timed-out or failed task stays failed until you decide otherwise. Output past `max_output_bytes` kills the process group.
- **One live server per `state_dir`** (exclusive lock). Two clients pointing at the same config means the second server fails to start; give each its own config and state dir if you need that.
- **Writes are serialised globally** and a writer excludes all readers, so overlapping workspaces cannot corrupt each other — but a long write task blocks everything else.
- **Recursion is refused.** A bridge started by a bridge task will not accept `start_task`. Delegation is one level deep.
- **Costs are the agent CLI's.** Tasks run under your existing subscriptions/keys for those CLIs. The only spend guard the bridge adds is Claude's `max_budget_usd` and the timeouts.

## Development

```sh
uv run pytest            # fixture tests; no live models, no cost
scripts/live_smoke.sh    # explicit live Claude smoke; costs real money, capped by max_budget_usd
```

Licensed under MIT.
