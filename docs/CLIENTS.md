# Bridge v2 clients

Any agent that can run a stdio MCP server can be a bridge client. Hermes may be first, but nothing
here is Hermes-specific: a **slot** is a named principal in the registry plus one token file, and
whichever agent runs the slot's command holds it.

## Contract

- **Transport:** stdio MCP. The client starts one process and speaks MCP on its stdin/stdout.
- **Command:** `scripts/spqr-v2 SLOT`, nothing else. It runs
  `python -m spqr_bridge.launch --token-file DIR/SLOT.token -- --config C --registry DIR/registry.toml`.
- **Credential:** `DIR/SLOT.token` (mode 0600). The launcher passes it on a pipe, so the token never
  appears in the client's config, argv, environment or MCP traffic. The client never sees it.
- **Tools:** `list_agents`, `start_task`, `list_tasks`, `get_task`, `cancel_task`. Without `grant_id` a job is
  read-only. The operator issues wider scope per job as a grant id ("use grant fix-login").
- **Stops are final:** `usage_exhausted`, retry/round caps and `no_progress` go back to the operator.
- **Shared owner (Phase 2, local only):** when `DIR/bridge.sock` exists, `scripts/spqr-v2 SLOT`
  becomes a thin forwarder to the `spqr-bridge` daemon, so every slot can be open at once and each
  still sees only its own jobs. Without the daemon it runs standalone, and only one client can
  hold the bridge at a time (the server locks its `state_dir`). Client configs are the same
  either way. No network listener. OpenCode, agy, sandboxed OMP jobs, and confined delegation
  jobs reach the internet but not services on this computer or its private networks unless the
  operator explicitly enables an OMP agent's `local_network = true`. HTTP for Tailscale is a separate step.
- **Swapping the holder:** point a different agent at the same slot and remove it from the old
  one. To cut someone off, set `enabled = false` on the slot or drop its digest from the registry.

Defaults: `DIR` is `~/.config/spqr` (override with `SPQR_CONFIG_DIR`). `C` is
`config/bridge.local.toml` in this repo (override with `SPQR_BRIDGE_CONFIG`). The registry must
be outside every `allowed_roots` entry, or v2 refuses to start; keep the token there too. Point
clients at the script's real path, not a symlink, so it can find the repo's `.venv`.

## Issue a slot (once, by the operator)

```sh
SPQR="/path/to/spqr-bridge"
ROOTS="/path/to/spqr-workspaces"
SPQR_CONFIG_DIR="${SPQR_CONFIG_DIR:-$HOME/.config/spqr}"
for spec in "claude-slot claude" "codex-slot codex" "opencode-slot opencode" "hermes-slot hermes" "agy-slot agy"; do
  set -- $spec
  "$SPQR/.venv/bin/python" -m spqr_bridge.slot new "$1" --dir "$SPQR_CONFIG_DIR" --agents "$2" --roots "$ROOTS"
done
```

This writes one token per slot and prints one `[principals.<slot>]` block per slot. Paste all five
blocks into `~/.config/spqr/registry.toml` and `chmod 600` it. The generated principals should keep
`allow_write = false`. The command never overwrites an existing token.

## Run the shared owner (once, by the operator)

```sh
"$SPQR/scripts/spqr-daemon" install      # writes ~/.config/systemd/user/spqr-bridge.service
systemctl --user daemon-reload && systemctl --user enable --now spqr-bridge
```

The daemon takes the same `state_dir` lock as a standalone bridge, so first stop any client that
holds the bridge standalone (for example restart the Hermes gateway after the daemon is up).
It is a systemd user service with control-group cleanup: stopping it stops every job it started.
A crash leaves `bridge.sock` behind; the next start removes it only after taking the state lock.

## One command per client

Below, `SPQR="/path/to/spqr-bridge"` and each client uses the matching slot issued above.

**Hermes** (`~/.hermes/config.yaml`):

```yaml
mcp_servers:
  spqr:
    command: "/path/to/spqr-bridge/scripts/spqr-v2"
    args: ["hermes-slot"]
    env:
      SPQR_CONFIG_DIR: "/path/to/spqr-config"
```

Then `/reload-mcp` or restart Hermes.

**Claude Code:**

```sh
claude mcp add -s user spqr -- "$SPQR/scripts/spqr-v2" claude-slot
```

**Codex:**

```sh
codex mcp add spqr -- "$SPQR/scripts/spqr-v2" codex-slot
```

**OpenCode:** OpenCode has a per-user MCP command, checked with `opencode mcp add --help`:

```sh
opencode mcp add --global spqr --env "SPQR_CONFIG_DIR=${HOME}/.config/spqr" -- \
  "$SPQR/scripts/spqr-v2" opencode-slot
```

**agy:** agy supports a per-user MCP command:

```sh
agy mcp add --env "SPQR_CONFIG_DIR=${SPQR_CONFIG_DIR:-$HOME/.config/spqr}" spqr \
  "$SPQR/scripts/spqr-v2" agy-slot
```

The worker wrapper starts agy with `--no-server`, `--sandbox`, rules that deny four D-Bus commands,
`--model gemini-4-hydrogen-high`, and `--add-dir` for the workspace. Its prompt is visible in the
process list. agy signs in through a filtered keyring proxy: the wrapper looks up agy's own login
item first, and a job can read that item only. It cannot read any other secret, or create, change or
delete one, but it can find out which entries exist in the default keyring. The wrapper refuses to
run without the proxy, or unless exactly one agy login is found.

Neither worker sees the host home. OpenCode jobs get none of its files, so they run without your
OpenCode login, config, plugins or sessions, on OpenCode's default model. agy jobs get only
`installation_id` and `trustedFolders.json` from `.gemini`, read-only. Everything a
job writes to its home is thrown away.

**Any other MCP client:** add a stdio server named `spqr` with command
`$SPQR/scripts/spqr-v2` and the matching slot argument. If the client strips `HOME`, also set
`SPQR_CONFIG_DIR=$HOME/.config/spqr`.

Check it: ask the agent to call `list_agents`. If it fails, the reason is on stderr (client log)
and, for auth failures, in `<state_dir>/auth-failures.log`.

## Dispatch Ledger, queue reasons, and OUTBOX seals

- Call `list_tasks` (default 20, maximum 100) to recover IDs after a session reset. It lists
  only the authenticated slot's retained jobs, newest first, with agent, state and
  timestamps. It never returns prompts, result text, or workspaces. The legacy
  unauthenticated v1 server does not expose a ledger.
- `get_task` can include `queue_reason` while queued: `worker_slot`,
  `active_reader_lease`, `active_writer_lease`, or `lease_queue` (earlier work
  is ahead of this job under the bridge's FIFO lease policy). No reason is emitted while
  a job is between waits or eligible to advance. This is a point-in-time observation,
  not an ETA or a report about another slot's work.
- Terminal `get_task` results include a versioned `dispatch_seal` with the observed
  lifecycle, exit code, and whether result text was returned or truncated. A successful
  agent run is **unverified** by default, even if the agent says tests passed.

To place an independent seal alongside an OUTBOX delivery, run the following locally
as the operator, from the task's workspace. Choose a check you trust and review the
checkout first: tests can execute workspace code. The check is never supplied by the
agent or exposed as an MCP tool. Use the slot that owns the task.

```sh
SLOT=codex-slot
"$SPQR/.venv/bin/python" -m spqr_bridge.verify_dispatch \
  --socket "$HOME/.config/spqr/bridge.sock" \
  --token-file "$HOME/.config/spqr/$SLOT.token" \
  --check-id unit-tests t_YOUR_TASK_ID -- "$SPQR/.venv/bin/python" -m pytest -q \
  > dispatch-seal.json
```

The command prints a separate JSON receipt for the operator to keep in OUTBOX. Exit
code 0 from the selected check stamps `verified`, nonzero stamps `check_failed` and
the CLI exits 1. Only the observed check is verified, not every claim or a historical
snapshot of the checkout. Failed, cancelled, interrupted, and timed-out jobs retain
their own seal and never run the verifier. This does not update or publish the job
record, upload OUTBOX files, or add a verifier capability to any agent.
