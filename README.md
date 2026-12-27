# SPQR Bridge

A local stdio MCP server that delegates bounded tasks to installed agent CLIs. Jobs have an allowed
workspace, an access mode, a timeout, and process-group cleanup. The bridge stores no provider secrets.

## Install

Create a local checkout from your repository source, then run the bridge from that checkout:

```sh
git clone <repository-url> /absolute/path/to/SPQR-bridge
cd /absolute/path/to/SPQR-bridge
uv sync --frozen
cp config/bridge.example.toml config/bridge.local.toml
```

Edit the absolute binary paths and worker roots in `config/bridge.local.toml`, then start the stdio
server with:

```sh
uv run --locked spqr-bridge --config /absolute/path/to/SPQR-bridge/config/bridge.local.toml
```

The repository also contains Claude Code, Codex, Gemini CLI, and generic MCP manifest forms. The
plugin manifests start the same local server and bundle the delegation skill.

## First run and configuration

If the selected config file does not exist, the bridge creates it with detected CLIs, writes disabled,
OMP and Hermes disabled, a Claude budget cap, and an isolated default worker root. The bridge never
overwrites an existing config. Set `allowed_roots` to the project directories you actually delegate,
enable only the agents you use, and treat `env_passthrough` as names only.

Config loading is bounded and strict: unknown keys, malformed TOML, non-UTF-8 input, relative paths,
and roots overlapping the bridge runtime are rejected without echoing config contents.

## Tool contract
| Tool | Input | Notes |
|---|---|---|
| `list_agents` | — | policy, access modes, binary presence, operator live-verified flag; no model call |
| `doctor` | — | `--version` plus a `--help` text scan, 5 s timeouts; `flags_not_advertised` is informational only (Claude hides `--max-turns` from help but accepts it); `model_requests_made: false`; `provider_ready` is always "not checked" |
| `start_task` | `agent_id`, `task`, `workspace`, `context?`, `access` (`read_only`\|`write`), `timeout_seconds?`, `idempotency_key?` | returns `task_id` immediately |
| `get_task` | `task_id`, `wait_seconds` 0..10 | state, `result_text` (≤ snippet_bytes), `error`, `return_code`, timings, truncation flags, `session_id`, whitelisted numeric `usage`, bounded `permission_denials` (count + ≤20 scrubbed items), `warnings`, scrubbed `stderr_tail` |
| `cancel_task` | `task_id` | returns only after the process group is killed and reaped; idempotent; concurrent calls share one cleanup |

Task states are `queued`, `running`, `succeeded`, `failed`, `cancelled`, `timed_out` and
`interrupted`. Error codes are prefixed, for example `unknown_agent:`, `agent_disabled:`,
`binary_missing:`, `access_denied:`, `workspace_denied:`, `invalid_timeout:`, `queue_full:`,
`idempotency_conflict:` and `recursion_denied:`.

## Optional authenticated daemon

The v2 daemon and authenticated transports remain available for deployments that need a shared owner.
Keep the registry, socket directory, state directory, and worker roots separate, and use the daemon's
documented launch wrapper rather than starting a second owner for the same state directory.

Threat model and hardening details: `docs/SECURITY.md`.

The authenticated v2 bridge also supports the Dispatch Ledger, queue reasons, and OUTBOX seals.

## Client setup

Use the client-specific MCP registration command with the absolute path to this checkout and its
config file. Hermes-to-Hermes collaboration can continue through Hermes-native delegation tools.

Run **one server per state_dir**. A second process on the same state dir fails with a lock error.
For multiple instances, give each its own config with a distinct `state_dir`.

The portable delegation workflow is in `skills/spqr-agent-delegation/SKILL.md`.

## Limitations
- **Linux only.** Workspace pinning uses `/proc/self/fd`, and process control uses POSIX sessions
  and process groups plus `fcntl`. Nothing was tested on macOS or Windows.
- Keep allowed roots separate from the running bridge source, its `--config` file, its Python
  environment and enabled agent binaries. Startup rejects overlap in either direction, including
  symlink targets, and job admission and launch recheck the workspace. The shared daemon also
  requires the registry, socket directory and state directory outside all allowed roots.
- The allowlist sets the launch cwd. With delegation off, each CLI supplies its own restrictions.
  With delegation on, tool-capable workers use bubblewrap, Landlock ABI 9 and a seccomp keyring
  filter via `libseccomp.so.2`. See `docs/SECURITY.md` for runtime requirements.
- Writes (if ever enabled) are serialised **globally**: one writer excludes every other task.
- Jobs are server-local asyncio tasks. They are **not durable**. A graceful shutdown stops and
  reaps every job's process group. An abrupt SIGKILL or crash of the bridge skips that cleanup, and
  agent processes **may keep running**. On restart, queued/running records become `interrupted`.
  That is a bookkeeping state, **not** proof that the old processes died. The bridge does not kill
  persisted PIDs on restart, because PIDs can be reused. Crash containment (cgroup/service manager)
  is deferred. There are no automatic retries or fallback.
- `doctor`'s `flags_not_advertised` only scans help text. A listed flag may still be accepted (live
  Claude runs accept `--max-turns`). Only a live smoke proves acceptance.
- OMP's JSON output format is unverified, so its parsing is best-effort. OMP is disabled.
- Results are untrusted text. Verify files and tests independently.

Docs: `PLAN.md`, `docs/RESEARCH.md`, `docs/SECURITY.md`, `docs/VERIFICATION.md`.
