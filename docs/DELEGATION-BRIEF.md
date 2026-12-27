# Build brief: delegation chains (SPQR bridge)

Jimmy's rulings, Dec 4:
- "Yes, all 7": all 7 slots may make changes, with grants that do not quietly expire (already
  implemented: 3650-day maximum grant length), and agents may pass tasks down a chain.
- "Yes, build it": per-job short-lived credentials, a record of who launched whom, refuse past
  level 3, a child never gets more access than its parent, workers kept away from slot token files.

## Requirements

1. **Switch, off by default.** A `[server]` setting `delegation` (default false). When false,
   behaviour is what it is today: bridge-launched agents cannot start tasks and get no credential.
2. **Levels.** A task started by a slot is level 1, its child 2, its grandchild 3. Anything that
   would create level 4 is refused. 3 is a hard maximum in code; config may only lower it.
3. **Lineage is the daemon's own record.** Store parent task, root task and level per job. Derive
   them only from the authenticated job credential, never from an environment variable, header or
   tool argument. `SPQR_BRIDGE_DEPTH` remains defence in depth only.
4. **Per-job credential.** Random, unique per job, only its digest stored, usable only for that job
   while it is running, dead on any terminal state, timeout, cancel, shutdown or restart. It is not
   a slot token and cannot be exchanged for one.
5. **Child never exceeds parent.** Access (a read_only parent cannot create a write child), agents,
   workspace (inside the parent's workspace), timeout (within the parent's remaining time) and
   grant. A child cannot name a different grant. Revoking or expiring the grant or disabling the
   originating slot stops descendants too. Cancelling or ending a parent cancels its descendants.
   A job sees only its own children. Usage stops and loop caps count across the whole tree, and
   the tree has a bounded total number of jobs.
6. **No deadlock.** `max_concurrency` is 2 today and writes are serialised globally. A parent
   waiting on a child, three levels deep, including write chains, must make progress or be refused
   cleanly. Two unrelated writers must still never run at once.
7. **Workers cannot read slot tokens.** Any launched worker that has tools must be OS-confined
   (bubblewrap) so it cannot read `~/.config/spqr` (tokens, registry, keys, backups, daemon
   socket), the bridge state directory, other jobs' temp directories, `~/.ssh` or `~/.gnupg`, and
   cannot escape through the systemd user bus, the session D-Bus or another process's `/proc`.
   Fail closed if the confinement cannot be applied. This applies to codex as well as omp.
   Command agents (operator-written inbox scripts, tool-less ollama) get no credential.
8. **Reaching the bridge.** A confined worker that is allowed to delegate (level 1 or 2) gets a
   job-scoped bridge connection only: for example a private per-job socket plus the job credential,
   offered to codex and omp as an MCP server. If an adapter cannot do this safely, leave it out and
   say so. Level 3 gets nothing.
9. **Keep** the existing safety check that no allowed root may contain the registry, socket or
   daemon state.
10. **Tests** for every requirement above, including hostile cases: forged or replayed job
    credential, stripped depth variable, level 4, read-only parent asking for write, workspace and
    agent escape, a confined process trying to read a decoy token file, and the deadlock cases.
    All existing tests must still pass with the switch off.
11. **Docs.** Update `docs/DESIGN-V2.md` so it matches the new rules, including the write-grant
    change (all 7 slots may hold write grants; grants may last up to 3650 days, replacing the
    24-hour rule; without a grant_id a job is still read-only) and delegation as built. Mark the
    superseded lines. Record both rulings in `docs/DECISIONS-V2-JIMMY.md`; update
    `docs/SECURITY.md`. State residual risks plainly.

## Limits
Work only in this worktree. Do not edit the live checkout, `~/.config/spqr`, any service, or any
token. Do not enable the switch outside tests. Do not commit or push. Use `.venv/bin/python -m
pytest`. Report what you could not run.
