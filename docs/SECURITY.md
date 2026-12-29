# Security boundaries — SPQR Agent Bridge

**Summary:** the bridge enforces policy and supervises worker processes. It applies an
operating-system boundary to sandboxed OMP jobs and to tool-capable workers when daemon
delegation is enabled. With delegation disabled, unsandboxed backends retain their backend
restrictions.
**Platform: Linux only** (`/proc/self/fd` pinning, POSIX process groups, `fcntl`). Nothing is
claimed for macOS or Windows.

## What the bridge enforces
- **No caller-controlled execution.** Task starts accept agent ID, task, context, workspace, access,
  timeout, idempotency key and grant ID. Executables, argv, env, model and provider come from the trusted
  operator registry (`--config`), validated strictly (unknown keys rejected, absolute binaries).
- **argv only, never a shell.** `asyncio.create_subprocess_exec`; prompt and context go on **stdin**, so
  text like `--dangerously-skip-permissions`, `@/etc/passwd` or `$(...)` stays literal (tested).
- **Workspace allowlist.** Canonical `resolve(strict=True)`; symlinks are followed and the target is
  checked against allowed roots by path component (`/root-evil` ≠ `/root`); must be an existing
  directory outside the bridge state dir. The allowlist defines launch cwd and supplies the
  workspace mount path in delegation mode.
- **Workspace pinning.** At admission the canonical directory is opened (`O_DIRECTORY|O_NOFOLLOW|
  O_CLOEXEC`), and its `/proc/self/fd` path and dev/ino are checked against the policy. The fd stays
  with the queued job. Just before spawn the bridge re-checks that the fd still points at the
  admitted path and that the path still names the same dev/ino, and rejects any change as
  `workspace_changed`. The launcher sets cwd with `/proc/self/fd/<fd>`, so a path swap after
  the last check cannot redirect the launch. Confined workers receive a bind mount from that
  cwd and no inherited directory fd. The daemon closes its fd on
  duplicate/idempotent return, admission failure, cancel, completion and shutdown. A same-user
  process can still move the directory or an ancestor after launch.
- **Control-plane placement.** Every job-owning CLI rejects allowed roots that contain or are
  inside the running bridge package, the selected `--config` file, Python's purelib or platlib,
  the active virtual environment, or any enabled agent executable or configured sandbox executable.
  Checks cover configured symlink paths and resolved targets. Job workspace admission and launch
  recheck the same boundary. The shared daemon also refuses any root containing its registry,
  socket directory or state directory. All seven slots may be issued write grants subject to slot
  and agent ceilings. Explicit grant expiry may be up to 3650 days after issuance. A start without
  `grant_id` has read-only scope.
- **Minimal environment.** Workers receive an allowlisted baseline and operator-listed variable
  *names*. Confined workers receive private HOME, XDG paths and `/tmp`, and the launcher filters
  loader, interpreter and bus variables. Unconfined workers use a private TMPDIR under
  `<state>/tmp/<task_id>` (0700). The daemon removes the task directory at cleanup.
- **Delegation guard.** Delegation defaults off. In the shared daemon's delegation mode, the
  daemon identifies the parent from the authenticated job credential and records the root,
  parent and level. A slot starts at level 1 and no call can create level 4. Resetting
  `SPQR_BRIDGE_DEPTH` does not change a job's recorded lineage. Child jobs can only narrow
  the parent's access, permitted agents, workspace and remaining time, and use the same grant.
  A job credential is scoped to direct children for lookup and cancellation.
- **Job credentials.** Each eligible Codex or OMP worker receives its own random bearer credential
  and private Unix socket. The daemon keeps the digest in its authentication record and binds
  verification to that socket's job. The credential expires when execution ends or the job is
  stopped, and daemon restart clears it. Jobs at the configured depth limit and command jobs
  receive no job credential. The job socket offers `list_agents`, `start_task`, `get_task` and
  `cancel_task` through a stdio MCP forwarder.
- **Worker confinement.** Sandboxed OMP jobs, and all tool-capable workers in delegation mode, start under
  bubblewrap with a private PID namespace and `/proc`, private home and runtime directories,
  a restricted filesystem mount list and a pinned workspace mounted read-only or read/write
  according to job access. The worker cannot mount the host's slot credential directory,
  SSH and GnuPG directories, daemon state, or other jobs' temporary directories. Landlock
  permits only the job's private host Unix socket endpoint when present. This blocks the
  systemd user bus and Unix session D-Bus. A seccomp filter inherited by the worker and its children
  rejects `keyctl`, `add_key` and `request_key` with `EPERM`. The worker cannot read, modify or
  join keyrings through those syscalls. The launch fails closed if the required bubblewrap
  namespaces, Landlock ABI 9, system Python bootstrap or libseccomp filter are unavailable.
  Each job gets its own network through `pasta`. It reaches public IPv4 addresses, but not
  loopback, private, link-local or Tailscale IPv4 ranges, and it has no IPv6. DNS goes through
  `pasta` to the host's resolver. The launch fails if `pasta`, `ip` or `setpriv` is missing.
  `local_network = true` on an omp agent turns this off for that agent, for a model server on
  this computer. The OpenCode and agy worker scripts use the same network.
- **Tree termination.** The daemon revalidates the slot and grant on job requests and polls
  active delegation jobs every 0.5 seconds. Revocation stops the affected tree. Parent exit,
  timeout or cancellation stops descendants, and usage exhaustion stops the tree. Cleanup
  can take longer than the polling interval due to the process kill grace period.
- **Bounds.** Timeout ≤ `max_timeout_seconds`; stdout capped at `max_output_bytes`. On cap, the
  process group is killed and the task fails with `output_limit_exceeded` (bytes past the cap are
  drained and discarded until the kill). stderr keeps only the last 4 KiB. `result_text` is cut at
  `snippet_bytes`.
- **Process groups and single-owner lifecycle.** Each agent starts in a new session. Timeout, cancel,
  output cap, graceful shutdown and even normal exit send SIGTERM to the group, wait
  `kill_grace_seconds`, then SIGKILL. Each job has one runner task that is never `Task.cancel`led.
  Cancel and shutdown set an idempotent stop event and await that runner (shielded). The spawn is
  never abandoned mid-creation. The terminal state is published, and the slot and lease released,
  only after the group has been killed and the leader reaped. Doctor probes use the same helper
  (`procs.run_group`), including when the doctor call itself is cancelled. Tests cover
  SIGTERM-ignoring fixtures, concurrent cancels and cancels during spawn. A descendant that
  calls `setsid()` leaves the process group. Confined workers also have a private PID namespace.
- **Leases.** One global reader/writer lease with FIFO grants between roots. Delegation assigns
  a root's lease and concurrency permit to its entire tree through cleanup. One active child
  per parent can run while the parent waits. Same-tree processes with write scope can modify
  the same files concurrently, and unrelated writers remain mutually exclusive.
- **State.** State dir 0700, SQLite db 0600, exclusive `flock` (one live server per state dir).
  Parameterised SQL. Raw prompts are **not** stored (only a SHA-256 request hash for idempotency).
  Retained data includes metadata, ≤`snippet_bytes` of result and a scrubbed stderr tail. Recent
  v2 records and grant-associated records can survive the `retain_jobs` pruning limit because
  loop caps use them. Cap enforcement can retain grant-associated results for up to 3650 days
  even after the count limit is reached. In-memory job control state is dropped when a job
  turns terminal. Clearing `.state/` is an operator decision (server stopped). Stored `usage` is a whitelist of numeric metrics
  and is always valid JSON. Unreadable legacy values come back as `null` plus a `warnings` entry.
- **Secret scrubbing** of results, errors and stderr is best-effort regex redaction (sk-…, Bearer,
  key/token/secret/password=…, gh*_…, AIza…). It is not a guarantee.

## Per-backend enforcement
| Agent | read_only | write | Notes |
|---|---|---|---|
| Claude Code | `--restricted`, `Read,Grep,Glob`, `dontAsk`, strict empty MCP | Adds `Edit,Write` with `acceptEdits` | Confined in delegation mode. Bridge MCP unavailable. |
| Codex | Read-only workspace | Writable workspace | Native CLI sandbox with delegation off. Outer worker confinement and job bridge MCP when delegation is on and the level permits. |
| OMP | Read-only workspace with bubblewrap configured or delegation on | Requires configured sandbox and write permission | Sandboxed jobs receive an empty-root filesystem and an access-specific built-in tool list. Eligible delegated jobs also select the job bridge server with `--only-mcp spqr-bridge`. At the depth limit, `--no-tools` with `--tools` keeps the named built-ins and disables MCP. With neither delegation nor configured bubblewrap, read-only is prompt-level. |
| Command | Operator-supplied executable and argv | Write mode rejected | Trusted scripts or tool-less adapters. No job credential, bridge MCP or additional worker confinement. |

`doctor` scans each CLI's `--help` text and reports `flags_not_advertised`. This is informational
only: Claude omits `--max-turns` from its help, yet a live invocation accepted it. Acceptance is
proved only by a live smoke, which `doctor` never runs (it makes zero model requests).

Confinement mounts the configured executable directly. Configure a standalone Codex executable
when a package-manager shim requires launcher files outside the mounted runtime. For sandboxed
OMP jobs, the launcher reads `agent.db` through SQLite outside the sandbox and creates a 0600
per-job snapshot containing only active login rows, with refresh tokens retained only for
`google-antigravity`; all non-auth tables are empty. The snapshot is discarded with the job, so
provider refreshes cannot update the host database. Claude may need a provider API key explicitly
allowed by the operator.

## Residual risks

- Job credentials are bearer secrets. Anyone with a copied credential and access to its job
  socket can use its remaining authority until it expires. The same applies to operator-supplied
  slot credentials on the slot ingress. Keep slot credentials out of prompts and worker mounts.
- A write parent and write child can modify the same workspace concurrently. Jobs can expose
  files and data that the operator makes available to the worker. Outputs are untrusted, and
  secret scrubbing is best effort.
- Workers retain network access for provider calls. The boundary does not restrict
  traffic to public addresses or prevent a worker from using authority copied into its workspace or forwarded
  through operator-approved environment variables. Provider login material made available
  to the worker remains readable by that worker. Hard links and host bind mounts already
  inside a permitted workspace can expose externally sourced files.
- Command entries execute trusted operator-configured programs. A tool-capable executable
  configured as `command` runs outside the tool-capable worker boundary.

No network exposure by default: the daemon serves only its private Unix socket until an
operator configures the HTTP door (--http-bind/--http-port), which binds solely to a verified
Tailscale address, requires a bearer credential scoped to the http transport in the registry,
and authenticates every request before routing. HTTP and local slot IPC have independent
request budgets, each with a burst of 64 and a refill of 32 requests per second. No public proxy or Tailscale Funnel, no
forwarded-header trust, no durable execution, no automatic retries or model fallback.
**Crash containment depends on launch mode.** The production daemon checks that it is in a
systemd service with control-group cleanup. Delegation-mode bubblewrap workers also use
parent-death cleanup and a private PID namespace. Standalone runs rely on graceful process-group
cleanup, so a worker can survive an abrupt bridge crash. Restart marks interrupted jobs and does
not signal persisted PIDs because Linux may have reused them.
