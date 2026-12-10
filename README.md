# SPQR Agent Bridge

> *Caesar over the Rhine in ten days, with timber and nerve. This bridge went up in one night.*

**The receipts:** `caesarRUBICON.json` is the complete session export of the night this bridge was built — the research, the build, the failed review, the repair, the re-review, and one agent's spiral — token-shaped strings and personal identifiers redacted, everything else unedited.

A local **stdio MCP server** that lets Caesar (Hermes profile `caesar`) delegate bounded tasks to
independently installed agent CLIs: Claude Code, Codex, OMP, Hermes, Gemini CLI, Factory Droid and pi.
Each one runs its own agent loop.
It has five tools: `list_agents`, `start_task`, `get_task`, `cancel_task` and `doctor`.

For Hermes-to-Hermes collaboration, keep using native `delegate_task` / `message_agent` / Kanban.

## v2 — decided, in build

The product, in the operator's words: *"I tell an agent a task and it has the ability to task others."*

- **Principals, not possession.** Every caller is a named principal the operator designates. No identity, no service. The registry is operator-owned local config; adding or revoking a principal takes effect without a rebuild.
- **One daemon, many commanders.** A single long-lived bridge owns the job store; Hermes profiles and other clients connect instead of spawning their own server. Tailnet-only HTTP endpoint, per-principal tokens — never public, tokens never in git or logs.
- **Open roster.** Claude, Codex, OMP at launch, then Hermes, Gemini, Droid and pi; adding any agent in the operator's stable is registry config, never a rebuild. Chained delegation follows the same registry, depth, and scope rules.
- **Scope is set at the time of use.** No standing grants — each job carries the operator's per-job scope (read/write, workspaces, who it may task in turn). Sub-delegations inherit nothing broader; unspecified scope defaults to the minimum.
- **The limit is usage.** No per-job dollar cap layer. Usage exhaustion is a hard stop — no retries, no paid fallback, no provider-switching — reported as a usage-stop.
- **Loop guardrails.** Failure retries cap at 3–5, then stop and report. Progress loops cap at 5–10, with a no-new-state tripwire.
- **Jobs are owned and audited.** A job belongs to its principal; nobody reads or cancels another's jobs. Every call is audit-logged: principal, tool, job, agent, outcome.
- **Global delegation skill.** `spqr-agent-delegation` ships by default in every harness and profile; onboarding a new agent = the skill (knows how) + a registry entry (is allowed).

Borrowed from StarNet, adapted to the rules above: **Task Briefs** (a job that hits a real fork pauses and asks one concrete question with options instead of guessing), **OUTBOX** (deliverables land as real files), a **usage ledger** shown as-is — accounting, not a governor — and the **provable-state law**: the bridge reports only job state it can back with a signal. StarNet's per-job budget caps were considered and rejected; usage is the ceiling here.

- **Customization is core scope.** Agents: appearance, clothing, name, role, model, instructions, skills, permitted tools. World: room layouts, furnishings, cultural themes, team assignments.
- **Savable workflows.** Named, reusable sequences of tasks, agent assignments, handoffs, review steps, and completion criteria — duplicate, edit, reuse with different inputs; manual or scheduled starts; unattended limits and input points set per workflow. Editing creates a new version; every run keeps its own brief, history, memory references, and deliverables. Workflows are saved *orders*, issued through the bridge when run — not boards. Kanban means no one is delegating.
- **The Library staple.** Every order — every task brief and handoff — carries the standing order: **"Remember to read and write in the Library."** Read the relevant entries before acting; record findings, decisions, and results afterward; link what you read and wrote in the completion report. Enforced by the machinery, not politeness: the bridge stamps it onto every brief and handoff at issue time, completion requires cited Library reads and writes, and memory activity is audited and visible.

## Quickstart
```sh
cd "/home/jimmy/Projects (jimmy's)/SPQR"
uv sync                                    # project-local .venv from uv.lock (mcp==2.3.0)
uv run pytest                              # deterministic tests with FAKE agent fixtures; no model calls
cp config/bridge.example.toml config/bridge.local.toml   # already present on this machine
.venv/bin/spqr-bridge --config config/bridge.local.toml # speaks MCP on stdin/stdout
```
Live smoke (real Claude call, costs money, budget capped at $0.20 in the local config):
```sh
sh scripts/live_smoke.sh
```
After it passes, set `live_verified = true` for `claude` in `config/bridge.local.toml`. That flag
is only informational and is reported by `list_agents`/`doctor`.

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

## Agent status on this machine
| Agent | Registry default | Status |
|---|---|---|
| claude | enabled, read_only+write | Caesar's earlier live print-mode smoke passed; bridge live smoke **not yet run**; write mode **unverified** |
| codex | disabled | logged in, but bounded live calls never completed; enable after a successful smoke |
| omp | disabled, read_only+write | live calls timed out; flags verified against omp 19.4.11; **unverified against a live run** |
| hermes | disabled, read_only+write | no read/write flag in Hermes 1.0.0 (see the table below); **unverified against a live run** |
| gemini | enabled, read_only+write | read-only: `--approval-mode plan --skip-trust`; write: `auto_edit`; **unverified against a live run** |
| droid | enabled, read_only+write | read-only is droid's default autonomy level; write: `--auto low`; **unverified against a live run** |
| pi | enabled, read_only+write | read-only tools `read,grep,find,ls`; write adds `edit,write`; **unverified against a live run** |
| opencode | not included | skipped: `opencode run` takes the prompt as an argument, not on stdin |
| cursor-agent | not included | skipped: the prompt is positional only, so it cannot travel on stdin |
| amp | not included | skipped: no enforced read-only (no approval system, no local sandbox) |
| copilot | not included | skipped: the final JSON record shape is undocumented, so parsing cannot be strict |

## Installing into Hermes (operator action; not performed by the implementer)
Use the Hermes native custom-server CLI for the `caesar` profile (not the catalog manager), with
absolute paths:
```sh
hermes --profile caesar mcp add spqr-bridge \
  --command "/home/jimmy/Projects (jimmy's)/SPQR/.venv/bin/spqr-bridge" \
  --args --config "/home/jimmy/Projects (jimmy's)/SPQR/config/bridge.local.toml"
hermes --profile caesar mcp test spqr-bridge
```
Then start a fresh Hermes session and run `/reload-mcp`. No env is needed beyond the defaults.
`HOME` and `PATH` must reach the bridge so the CLIs can find their own auth.

**Removal:** `hermes --profile caesar mcp remove spqr-bridge`. Job history in `.state/` is kept.
Deleting it is a separate, destructive decision for the operator: stop the server first and review
what you are removing. Nothing in this repo deletes it for you.

Run **one server per state_dir**. A second process on the same state dir fails with a lock error.
For multiple instances, give each its own config with a distinct `state_dir`.

The portable Caesar workflow is in `skills/spqr-agent-delegation/SKILL.md` (copy it manually if wanted).

## Limitations
- **Linux only.** Workspace pinning uses `/proc/self/fd`, and process control uses POSIX sessions
  and process groups plus `fcntl`. Nothing was tested on macOS or Windows.
- This is not an OS sandbox. The workspace allowlist only sets the launch cwd. Enforcement comes
  from each CLI's own permissions/sandbox. See `docs/SECURITY.md`.
- The configured allowed root contains this project's source, config and `.state/`. Excluding the
  state dir as a cwd is **not** filesystem protection. Point `write` tasks at a separate worker
  directory, not at the control plane.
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
- **OMP's read_only lock is a tool allowlist**, not an OS sandbox: `--no-tools` loads only the tools
  named in `--tools` (no MCP, LSP, extensions or memory). `write` adds `edit,write`; bash is never
  listed. Edits still need OMP's approval mode to auto-approve them; its default is `yolo`.
- **Hermes has no read/write split.** It exposes no permission flag, so `access=write` is accepted
  but builds the same command as `read_only`; neither mode is enforced. Hermes' own profile toolsets
  decide what the worker can touch.
- Hermes, Gemini, Droid and pi are unverified against a live run: only their installed help text was
  checked. Their argv and parsing are exercised by FAKE fixtures, which prove shape, not behaviour.
- Results are untrusted text. Verify files and tests independently.

Docs: `PLAN.md`, `docs/RESEARCH.md`, `docs/SECURITY.md`, `docs/VERIFICATION.md`.

## Worker adapters: headless command, read-only lock, status
Every command below was read from that CLI's own installed `--help` in this build, and the exact
help page is named in the note under the table. No adapter has been run against a live model.
The prompt always travels on **stdin**; no task text is ever placed on argv.

| Agent | Headless command (prompt on stdin) | Read-only lock available | Status |
|---|---|---|---|
| claude | `claude -p --output-format json --restricted --tools Read,Grep,Glob` | yes: tool allowlist + permission mode | enabled |
| codex | `codex exec --json --sandbox read-only -C <ws> -` | yes: native sandbox | disabled |
| omp | `omp --no-tools --tools read,grep,glob -p --mode json` / write adds `edit,write` to `--tools` | yes: tool allowlist (`--no-tools`) | disabled |
| hermes | `hermes --profile <p> chat --oneshot --query-file - --format stream-json --source tool` | **no**: no read-only or permission flag, `-z` auto-bypasses approvals, and `-t` takes whole toolsets while the `file` toolset is read+write | disabled |
| gemini | `gemini -p "" --approval-mode plan` / write `--approval-mode auto_edit` `--output-format json --skip-trust` | yes: `plan` is read-only, `auto_edit` approves edit tools only (shell still needs approval); `--skip-trust` stops a silent downgrade to `default` | enabled |
| droid | `droid exec -o json` / write `--auto low` | yes: no `--auto` is read-only; `--auto low` allows file edits in non-system directories | enabled |
| pi | `pi --print --mode json --no-session --tools read,grep,find,ls` / write adds `edit,write` | yes: tool allowlist, but pi has no sandbox | enabled |
| opencode | — | config-only permission rules, and `opencode run` cannot take the prompt on stdin | skipped |
| cursor-agent | — | prompt is positional only (`cursor-agent -p "<text>"`); `--mode=ask` exists but the stdin prompt does not | skipped |
| amp | — | no approval system and no local sandbox: nothing enforces read-only | skipped |
| copilot | — | approvals are denied off-TTY, but the final JSON record shape is undocumented | skipped |

Verified help pages: `hermes chat --help` and `hermes --help` (Hermes Agent v1.0.0, 2026.9.24) for
`--query-file`/`--oneshot`/`--format` and `-p/--profile`; `gemini --help` for `-p`, `--approval-mode`,
`--output-format`, `--skip-trust` and the `auto_edit` choice; `droid exec --help` for `-o`, `--auto`
and the autonomy-level block ("By default, it runs in read-only mode"); `pi --help` for `--print`,
`--mode`, `--no-session`, `--tools` and the tool list (`read`, `bash`, `edit`, `write`, ...);
`omp --help` (OMP 19.4.11) for `-p/--print`, `--mode`, `--tools`, `--no-tools` and the built-in
tool names (`read`, `grep`, `glob`, `edit`, `write`, `bash`, ...).
Hermes 0.19.0 on PyPI has none of `--query-file`, `--format` or `--profile`, so the adapter targets
the 1.0.0 CLI and ships disabled. `doctor` lists any flag the installed Hermes does not advertise.
