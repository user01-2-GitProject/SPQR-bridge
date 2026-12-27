#!/usr/bin/env python3
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path


try:
    from spqr_bridge.confinement import _BOOTSTRAP
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    from spqr_bridge.confinement import _BOOTSTRAP


MAX_TASK_BYTES = 100_000
PRIVATE_HOME = Path("/home/spqr-worker")
SYSTEM_PATHS = (
    "/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc/hosts", "/etc/resolv.conf",
    "/etc/nsswitch.conf", "/etc/passwd", "/etc/group", "/etc/ld.so.cache", "/etc/localtime",
    "/etc/ssl/certs", "/etc/ssl/cert.pem", "/etc/ssl/openssl.cnf", "/etc/ca-certificates", "/etc/pki",
)
SYMLINK_PATHS = {"/bin", "/sbin", "/lib", "/lib64"}
PROTECTED_HOME_PATHS = (
    ".aws", ".cache", ".claude", ".claude.json", ".codex", ".config", ".gemini", ".gnupg",
    ".hermes", ".local", ".netrc", ".npmrc", ".omp", ".pypirc", ".ssh",
)
AGY_MODEL = "gemini-4-hydrogen-high"
AGY_SETTINGS = json.dumps({
    "permissions": {
        "allow": ["read_file(*)"],
        "deny": ["command(secret-tool)", "command(busctl)", "command(dbus-send)", "command(gdbus)"],
    },
})


def _paths_overlap(left: Path, right: Path) -> bool:
    return left == right or left.is_relative_to(right) or right.is_relative_to(left)


def _validate_workspace(workspace: Path, home: Path) -> None:
    protected = tuple((home / relative).resolve() for relative in PROTECTED_HOME_PATHS)
    if workspace == home or home.is_relative_to(workspace):
        raise ValueError("workspace overlaps the protected home path")
    if workspace == Path("/tmp") or any(_paths_overlap(workspace, path) for path in protected):
        raise ValueError("workspace overlaps a protected home path")


def _state_bindings(kind: str, home: Path) -> tuple[tuple[Path, bool], ...]:
    if kind == "opencode":
        return tuple((home / relative, writable) for relative, writable in (
            (".config/opencode", False),
            (".local/share/opencode", True),
            (".cache/opencode", True),
        ) if (home / relative).is_dir())
    gemini = home / ".gemini"
    if not gemini.is_dir():
        return ()
    bindings = [(gemini, False)]
    for relative in ("sessions", "tmp"):
        path = gemini / relative
        if path.is_dir():
            bindings.append((path, True))
    return tuple(bindings)


def _private_dirs(targets: tuple[Path, ...]) -> list[Path]:
    directories = {PRIVATE_HOME}
    for target in targets:
        current = target.parent
        while current != Path("/"):
            directories.add(current)
            current = current.parent
    return sorted(directories, key=lambda path: (len(path.parts), str(path)))


def _readonly_ancestors(targets: tuple[Path, ...]) -> tuple[Path, ...]:
    ancestors = set()
    for target in targets:
        current = target.parent
        while current not in (Path("/"), Path("/tmp"), PRIVATE_HOME):
            ancestors.add(current)
            current = current.parent
    return tuple(sorted(ancestors, key=lambda path: (len(path.parts), str(path))))


def _proxy_argv(ready_fd: int, bus: str, socket: str) -> list[str]:
    return [
        shutil.which("xdg-dbus-proxy") or "xdg-dbus-proxy",
        f"--fd={ready_fd}", bus, socket, "--filter",
        "--see=org.freedesktop.secrets",
        "--call=org.freedesktop.secrets=org.freedesktop.Secret.Service.*@/org/freedesktop/secrets",
        "--call=org.freedesktop.secrets=org.freedesktop.Secret.Collection.*@/org/freedesktop/secrets/collection/*",
        "--call=org.freedesktop.secrets=org.freedesktop.Secret.Item.*@/org/freedesktop/secrets/collection/*/*",
        "--call=org.freedesktop.secrets=org.freedesktop.DBus.Properties.*@/org/freedesktop/secrets/*",
        "--call=org.freedesktop.secrets=org.freedesktop.DBus.Introspectable.*@/org/freedesktop/secrets/*",
    ]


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
        _proxy_argv(child, bus, str(socket)),
        pass_fds=(child,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    os.close(child)
    readable, _, _ = select.select([ready], [], [], 5)
    if not readable or not os.read(ready, 1):
        os.close(ready)
        proxy.terminate()
        proxy.wait(timeout=5)
        shutil.rmtree(proxy_dir, ignore_errors=True)
        raise RuntimeError("could not start the keyring D-Bus proxy")
    os.chmod(socket, 0o600)
    return proxy, ready, str(socket)


def _system_mounts(command: list[str]) -> None:
    for name in SYSTEM_PATHS:
        source = Path(name)
        if source.is_symlink() and name in SYMLINK_PATHS:
            command += ["--symlink", os.readlink(source), name]
        elif source.exists():
            command += ["--ro-bind", name, name]


def _cli_mounts(command: list[str], cli: Path) -> None:
    resolved = cli.resolve(strict=True)
    directories = {cli.parent, resolved.parent}
    command.extend([arg for directory in _private_dirs(tuple(directories)) for arg in ("--dir", str(directory))])
    for directory in sorted(directories, key=str):
        command += ["--ro-bind", str(directory), str(directory)]
    for directory in _readonly_ancestors(tuple(directories)):
        command += ["--chmod", "0555", str(directory)]


def _sandbox_argv(kind: str, cli: Path, workspace: Path, state: tuple[tuple[Path, bool], ...],
                  task: str, proxy_socket: str | None, home: Path) -> list[str]:
    _validate_workspace(workspace, home)
    command = [
        shutil.which("bwrap") or "",
        "--die-with-parent", "--new-session", "--unshare-pid",
        "--tmpfs", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
        "--dir", "/run/spqr-seed",
    ]
    _system_mounts(command)
    _cli_mounts(command, cli)
    for directory in _readonly_ancestors((workspace,)):
        command += ["--chmod", "0555", str(directory)]
    targets = tuple(PRIVATE_HOME / source.relative_to(home) for source, _ in state)
    for target in targets:
        command += ["--dir", str(target)]
    for source, writable in state:
        target = PRIVATE_HOME / source.relative_to(home)
        command += ["--bind" if writable else "--ro-bind", str(source), str(target)]
    command += ["--ro-bind", str(workspace), str(workspace), "--dir", str(PRIVATE_HOME),
                "--chdir", str(workspace),
                "--setenv", "HOME", str(PRIVATE_HOME), "--setenv", "PATH", "/usr/bin:/bin",
                "--setenv", "TMPDIR", "/tmp", "--setenv", "CODEX_HOME", str(PRIVATE_HOME / ".codex")]
    for name in sorted(name for name in os.environ
                       if name.startswith(("XDG_", "DBUS_", "SYSTEMD_"))):
        command += ["--unsetenv", name]
    if proxy_socket is not None:
        command += ["--dir", "/run/spqr-job", "--dir", "/run/spqr-worker-runtime",
                    "--bind", proxy_socket, "/run/spqr-job/socket",
                    "--setenv", "XDG_RUNTIME_DIR", "/run/spqr-worker-runtime",
                    "--setenv", "DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/spqr-job/socket"]
    command += ["--chmod", "0555", "/"]
    command += ["--", "/usr/bin/python3", "-I", "-S", "-c", _BOOTSTRAP, "worker", str(cli)]
    if kind == "opencode":
        command += ["run", "--standalone"]
    else:
        command += ["--no-server", "--model", AGY_MODEL, "--sandbox", "--settings", AGY_SETTINGS,
                    "--add-dir", str(workspace), "--print-timeout", "24m", "--print", task]
    return command


def _read_task() -> tuple[str | None, str | None]:
    raw = sys.stdin.buffer.read(MAX_TASK_BYTES + 1)
    if len(raw) > MAX_TASK_BYTES:
        return None, f"task must be non-empty and at most {MAX_TASK_BYTES} bytes"
    try:
        task = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "task must be valid UTF-8"
    if "\x00" in task:
        return None, "task must not contain NUL bytes"
    if not task.strip():
        return None, f"task must be non-empty and at most {MAX_TASK_BYTES} bytes"
    return task, None


def run(kind: str) -> int:
    task, error = _read_task()
    if error is not None:
        print(f"{kind} worker: {error}", file=sys.stderr)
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
    cli = Path(cli_name_path).absolute()
    home = Path.home().absolute()
    proxy_info = None
    try:
        if home.resolve(strict=True) != home:
            raise ValueError("home must not be a symlinked path")
        state = _state_bindings(kind, home)
        if kind == "agy":
            proxy_info = _proxy()
            if proxy_info is None:
                raise RuntimeError("agy requires xdg-dbus-proxy and a session bus for keyring login")
        proxy_socket = proxy_info[2] if proxy_info else None
        argv = _sandbox_argv(kind, cli, workspace, state, task or "", proxy_socket, home)
        completed = subprocess.run(argv, input=task.encode("utf-8") if kind == "opencode" else None,
                                   check=False)
        return completed.returncode
    except (OSError, RuntimeError, ValueError) as error:
        print(f"{kind} worker: {error}", file=sys.stderr)
        return 127 if not isinstance(error, ValueError) else 2
    finally:
        if proxy_info is not None:
            proxy, ready, socket = proxy_info
            os.close(ready)
            if proxy.poll() is None:
                proxy.send_signal(signal.SIGTERM)
            proxy.wait(timeout=5)
            shutil.rmtree(Path(socket).parent, ignore_errors=True)
