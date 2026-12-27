#!/usr/bin/env python3
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path


MAX_TASK_BYTES = 100_000
PRIVATE_HOME = Path("/tmp/spqr-worker")
HIDDEN_DIRS = (
    ".aws", ".claude", ".codex", ".config/Antigravity", ".config/gh", ".config/gcloud",
    ".config/spqr", ".gemini", ".gnupg", ".hermes", ".omp", ".ssh",
)
HIDDEN_FILES = (".claude.json", ".docker/config.json", ".netrc", ".npmrc", ".pypirc")


def _state_sources(kind: str, home: Path) -> tuple[Path, ...]:
    if kind == "opencode":
        return tuple(home / relative for relative in (
            ".config/opencode", ".local/share/opencode", ".cache/opencode",
        ) if (home / relative).is_dir())
    return (home / ".gemini",) if (home / ".gemini").is_dir() else ()


def _private_dirs(targets: tuple[Path, ...]) -> list[Path]:
    dirs = {PRIVATE_HOME}
    for target in targets:
        current = target.parent
        while current != PRIVATE_HOME:
            dirs.add(current)
            current = current.parent
    return sorted(dirs, key=lambda path: (len(path.parts), str(path)))


def _proxy() -> tuple[subprocess.Popen[bytes], int, str] | None:
    proxy_binary = shutil.which("xdg-dbus-proxy")
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    bus = os.environ.get("DBUS_SESSION_BUS_ADDRESS") or f"unix:path={runtime}/bus"
    if proxy_binary is None or not (runtime / "bus").exists():
        return None
    proxy_dir = Path(tempfile.mkdtemp(prefix="spqr-worker-bus-"))
    socket = proxy_dir / "bus"
    ready, child = os.pipe()
    proxy = subprocess.Popen(
        [proxy_binary, f"--fd={child}", bus, str(socket), "--filter",
         "--talk=org.freedesktop.secrets"],
        pass_fds=(child,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    os.close(child)
    readable, _, _ = select.select([ready], [], [], 5)
    if not readable or not os.read(ready, 1):
        os.close(ready)
        proxy.terminate()
        proxy.wait(timeout=5)
        shutil.rmtree(proxy_dir, ignore_errors=True)
        raise RuntimeError("could not start the keyring proxy")
    return proxy, ready, str(socket)


def _sandbox_argv(kind: str, cli: Path, workspace: Path, state: tuple[Path, ...],
                  task: str, proxy_socket: str | None) -> list[str]:
    cli_target = PRIVATE_HOME / "bin" / "cli"
    workspace_target = PRIVATE_HOME / "workspace"
    command = [
        shutil.which("bwrap") or "",
        "--die-with-parent", "--new-session", "--unshare-pid",
        "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
    ]
    home = Path.home()
    hidden = set(HIDDEN_DIRS)
    hidden.add(".config/opencode" if kind == "agy" else ".gemini")
    for relative in sorted(hidden):
        path = home / relative
        if path.is_dir():
            command += ["--tmpfs", str(path)]
    for relative in HIDDEN_FILES:
        path = home / relative
        if path.is_file():
            command += ["--ro-bind", "/dev/null", str(path)]
    command += ["--tmpfs", "/tmp", "--dir", str(PRIVATE_HOME)]
    targets = tuple(PRIVATE_HOME / source.relative_to(home) for source in state)
    directories = (*targets, cli_target, workspace_target)
    for directory in _private_dirs(directories):
        command += ["--dir", str(directory)]
    for source in state:
        command += ["--bind", str(source), str(PRIVATE_HOME / source.relative_to(home))]
    command += ["--ro-bind", str(cli), str(cli_target), "--ro-bind", str(workspace),
                str(workspace_target), "--chdir", str(workspace_target),
                "--setenv", "HOME", str(PRIVATE_HOME), "--setenv", "TMPDIR", "/tmp"]
    if proxy_socket is not None:
        runtime = "/tmp/spqr-worker-runtime"
        command += ["--dir", runtime, "--bind", proxy_socket, f"{runtime}/bus",
                    "--setenv", "XDG_RUNTIME_DIR", runtime,
                    "--setenv", "DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime}/bus"]
    command.append("--")
    if kind == "opencode":
        command += [str(cli_target), "run", "--standalone"]
    else:
        command += [str(cli_target), f"--print={task}"]
    return command


def run(kind: str) -> int:
    task = sys.stdin.read()
    if not task.strip() or len(task.encode("utf-8")) > MAX_TASK_BYTES:
        print(f"{kind} worker: task must be non-empty and at most {MAX_TASK_BYTES} bytes", file=sys.stderr)
        return 2
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        print(f"{kind} worker: bubblewrap (bwrap) is required", file=sys.stderr)
        return 127
    cli_name = "opencode" if kind == "opencode" else "agy"
    cli_name_path = shutil.which(cli_name)
    if cli_name_path is None:
        print(f"{kind} worker: {cli_name} was not found on PATH", file=sys.stderr)
        return 127
    workspace = Path.cwd().resolve()
    cli = Path(cli_name_path).resolve()
    state = _state_sources(kind, Path.home().resolve())
    proxy_info = None
    try:
        if kind == "agy":
            proxy_info = _proxy()
        proxy_socket = proxy_info[2] if proxy_info else None
        argv = _sandbox_argv(kind, cli, workspace, state, task, proxy_socket)
        completed = subprocess.run(argv, input=task.encode("utf-8") if kind == "opencode" else None,
                                   check=False)
        return completed.returncode
    except (OSError, RuntimeError) as error:
        print(f"{kind} worker: {error}", file=sys.stderr)
        return 127
    finally:
        if proxy_info is not None:
            proxy, ready, socket = proxy_info
            os.close(ready)
            if proxy.poll() is None:
                proxy.send_signal(signal.SIGTERM)
            proxy.wait(timeout=5)
            shutil.rmtree(Path(socket).parent, ignore_errors=True)
