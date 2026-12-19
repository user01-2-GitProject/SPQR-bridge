# SPQR Bridge

SPQR Bridge is a local MCP server that lets a Claude client assign bounded tasks to installed agent CLIs and retrieve their results. It exposes `list_agents`, `doctor`, `start_task`, `get_task`, and `cancel_task`. Jobs have an allowed workspace, access mode, and timeout.

## Requirements

- **Linux only.** The bridge uses Linux `/proc`, POSIX process groups, and `fcntl`.
- Python 3.12 or newer and [uv](https://docs.astral.sh/uv/).
- Claude Code for the plugin, plus any agent CLI you enable. Each CLI needs its own installation and sign-in.

## Quick start

```sh
uv sync
cp config/bridge.example.toml config/bridge.local.toml
```

Edit `config/bridge.local.toml`: replace every `/ABSOLUTE/PATH/TO/...` placeholder with paths on your computer, set `allowed_roots` to the workspaces you intend to use, and enable only installed agents. The local config is ignored by Git. Then run:

```sh
uv run spqr-bridge --config config/bridge.local.toml
```

The server speaks MCP over standard input and output. To connect it to Claude Code from this checkout, run:

```sh
claude mcp add spqr-bridge -- uv run --project /absolute/path/to/SPQR-bridge spqr-bridge --config /absolute/path/to/SPQR-bridge/config/bridge.local.toml
```

Replace `/absolute/path/to/SPQR-bridge` with your checkout path. Alternatively, install this repository as a Claude plugin; its manifest starts the same server using the plugin root. Create the local config in the installed plugin directory before starting it.

## What the tools do

| Tool | Purpose |
| --- | --- |
| `list_agents` | Show configured agents, access modes, and availability. |
| `doctor` | Check installed binaries and advertised CLI flags without making model calls. |
| `start_task` | Start a bounded agent task and return a task ID. |
| `get_task` | Read task state and its result. |
| `cancel_task` | Stop a running task. |

The bridge uses each agent CLI's own permission controls. The workspace allowlist sets a launch directory; it is not an OS sandbox. See [security notes](docs/SECURITY.md) before enabling writes. For planned features, see [the roadmap](ROADMAP.md). Run `uv run pytest` for the local fixture tests.

Licensed under MIT.
