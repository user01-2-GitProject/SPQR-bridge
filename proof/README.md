# SPQR-Bridge — proof pack

## What SPQR-Bridge is

SPQR-Bridge is a local MCP server that lets one AI agent delegate a bounded
task to another AI agent — and get the result back. An agent asks the bridge
to run a job with a named peer (Claude Code, Codex, and others), with the
scope set up front: which workspace the job may touch, whether it's read-only
or may write, and a hard timeout. The bridge authenticates the caller,
admits or rejects the task, runs it, and returns the result — with a full
audit trail of every step. Stops are stops: if a job hits its limits, it
ends, and the record says so.

The code is public: **github.com/user01-2-GitProject/SPQR-bridge**

## What's in this folder

**`log-excerpt.txt`** — one complete round trip pulled from the bridge's own
job database, plus the all-time ledger. The headline entry: on 2026-12-07,
Claude Code handed Codex a read-only review job through the bridge
(`start_task`, outcome *admitted*); 92.6 seconds later the job record shows
*succeeded*, return code 0, with 5,863 characters of result — a review of 64
API route files — delivered back through the bridge. Across its life the
bridge has carried 128 tasks (78 succeeded), and its audit log holds 78,494
events.

**`spqr-bridge-proof-10s.mp4`** (and the same clip as a `.gif`) — a
9.5-second terminal-style playback of those real records: the daemon running
as a system service, the round trip above, and the newest audit rows showing
a client handshaking with the bridge on the night of 2026-12-08. It is a
playback of log records, not a staged demo — every line in it comes from the
files described here.

## What this proves — and what it doesn't

It proves the bridge is a working, running piece of software: agents really
do task each other through it, with scopes, timeouts, and receipts. It
doesn't claim anything about uptime guarantees or scale — this is one
machine's bridge, doing its job, with the receipts to show for it.
