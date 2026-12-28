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
    from spqr_bridge.bootstrap import _BOOTSTRAP, internet_only
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    from spqr_bridge.bootstrap import _BOOTSTRAP, internet_only


MAX_TASK_BYTES = 100_000
PRIVATE_HOME = Path("/home/spqr-worker")
SYSTEM_PATHS = (
    "/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc/hosts",
    "/etc/nsswitch.conf", "/etc/passwd", "/etc/group", "/etc/ld.so.cache", "/etc/localtime",
    "/etc/ssl/certs", "/etc/ssl/cert.pem", "/etc/ssl/openssl.cnf", "/etc/ca-certificates", "/etc/pki",
)
SYMLINK_PATHS = {"/bin", "/sbin", "/lib", "/lib64"}
SYSTEM_MOUNT_ROOTS = tuple(Path(path) for path in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc",
                                                    "/proc", "/dev", "/run", "/sys"))
PROTECTED_HOME_PATHS = (
    ".aws", ".cache", ".claude", ".claude.json", ".codex", ".config", ".gemini", ".gnupg",
    ".hermes", ".local", ".netrc", ".npmrc", ".omp", ".pypirc", ".ssh",
)
AGY_MODEL = "gemini-4-hydrogen-high"
AGY_READ_ONLY_NAMES = frozenset({
    "installation_id", "trustedFolders.json",
})
AGY_SETTINGS = json.dumps({
    "permissions": {
        "allow": ["read_file(*)"],
        "deny": ["command(secret-tool)", "command(busctl)", "command(dbus-send)", "command(gdbus)"],
    },
})


def _paths_overlap(left: Path, right: Path) -> bool:
    return left == right or left.is_relative_to(right) or right.is_relative_to(left)


def _is_system_path(path: Path) -> bool:
    return any(path == root or path.is_relative_to(root) for root in SYSTEM_MOUNT_ROOTS)


def _validate_workspace(workspace: Path, home: Path) -> None:
    protected = tuple((home / relative).resolve() for relative in PROTECTED_HOME_PATHS)
    if workspace == home or home.is_relative_to(workspace):
        raise ValueError("workspace overlaps the protected home path")
    if workspace == Path("/tmp") or any(_paths_overlap(workspace, path) for path in protected):
        raise ValueError("workspace overlaps a protected home path")


def _state_bindings(kind: str, home: Path) -> tuple[tuple[Path, bool], ...]:
    if kind == "opencode":
        return ()
    gemini = home / ".gemini"
    if not gemini.is_dir():
        return ()
    return tuple((path, False) for path in sorted(gemini.iterdir())
                 if path.name in AGY_READ_ONLY_NAMES)


def _private_dirs(targets: tuple[Path, ...]) -> list[Path]:
    directories = {PRIVATE_HOME}
    for target in targets:
        current = target
        while current != Path("/"):
            if current not in (Path("/tmp"), Path("/run")):
                directories.add(current)
            current = current.parent
    return sorted(directories, key=lambda path: (len(path.parts), str(path)))


def _readonly_ancestors(targets: tuple[Path, ...]) -> tuple[Path, ...]:
    ancestors = set()
    for target in targets:
        current = target.parent
        while current not in (Path("/"), Path("/tmp"), PRIVATE_HOME):
            if not _is_system_path(current):
                ancestors.add(current)
            current = current.parent
    return tuple(sorted(ancestors, key=lambda path: (len(path.parts), str(path))))


def _agy_login_item(bus: str) -> str:
    found = subprocess.run(
        ["busctl", f"--address={bus}", "--json=short", "call", "org.freedesktop.secrets",
         "/org/freedesktop/secrets", "org.freedesktop.Secret.Service", "SearchItems", "a{ss}",
         "2", "service", "gemini", "username", "antigravity"],
        capture_output=True, text=True, timeout=10, check=False,
    )
    if found.returncode != 0:
        raise RuntimeError("could not search the keyring for agy's login")
    items = [path for paths in json.loads(found.stdout)["data"] for path in paths]
    if len(items) != 1:
        raise RuntimeError(f"expected one agy login in the keyring, found {len(items)}; "
                           "sign in with 'agy' if there is none, or remove the extra one")
    return items[0]


def _proxy_argv(ready_fd: int, bus: str, socket: str, item: str) -> list[str]:
    call = "--call=org.freedesktop.secrets=org.freedesktop"
    root = "/org/freedesktop/secrets"
    return [
        shutil.which("xdg-dbus-proxy") or "xdg-dbus-proxy",
        f"--fd={ready_fd}", bus, socket, "--filter",
        "--see=org.freedesktop.secrets",
        f"{call}.DBus.Properties.Get@{root}",
        f"{call}.Secret.Service.OpenSession@{root}",
        f"{call}.Secret.Service.Unlock@{root}",
        f"{call}.Secret.Collection.SearchItems@{root}/aliases/default",
        f"{call}.Secret.Item.GetSecret@{item}",
    ]


def _proxy() -> tuple[subprocess.Popen[bytes], int, str] | None:
    proxy_binary = shutil.which("xdg-dbus-proxy")
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    bus = os.environ.get("DBUS_SESSION_BUS_ADDRESS") or f"unix:path={runtime}/bus"
    if proxy_binary is None or not (runtime / "bus").exists():
        return None
    item = _agy_login_item(bus)
    proxy_dir = Path(tempfile.mkdtemp(prefix="spqr-worker-bus-"))
    socket = proxy_dir / "bus"
    ready, child = os.pipe()
    proxy = subprocess.Popen(
        _proxy_argv(child, bus, str(socket), item),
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
    for directory in sorted(directories, key=str):
        if not _is_system_path(directory):
            command += ["--ro-bind", str(directory), str(directory)]
    for directory in _readonly_ancestors(tuple(directories)):
        command += ["--chmod", "0555", str(directory)]


def _sandbox_argv(kind: str, cli: Path, workspace: Path, state: tuple[tuple[Path, bool], ...],
                  task: str, proxy_socket: str | None, home: Path) -> list[str]:
    _validate_workspace(workspace, home)
    resolved_cli = cli.resolve(strict=True)
    if cli.parent == home or resolved_cli.parent == home:
        raise ValueError("CLI must not be placed directly in home")
    command = [
        shutil.which("bwrap") or "",
        "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
        "--unshare-user", "--uid", str(os.getuid()), "--gid", str(os.getgid()),
        "--cap-drop", "ALL", "--clearenv",
        "--tmpfs", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
        "--dir", "/run/spqr-seed",
    ]
    state_targets = tuple(PRIVATE_HOME / source.relative_to(home) for source, _ in state if source.is_dir())
    private_targets = state_targets
    if kind == "opencode":
        private_targets += tuple(PRIVATE_HOME / relative for relative in (
            ".cache/opencode", ".config/opencode", ".local/share/opencode"))
    if kind == "agy":
        private_targets += (PRIVATE_HOME / ".gemini", PRIVATE_HOME / ".gemini/sessions",
                            PRIVATE_HOME / ".gemini/tmp", PRIVATE_HOME / ".gemini/antigravity-cli",
                            PRIVATE_HOME / ".gemini/config")
    cli_directories = (cli.parent, resolved_cli.parent)
    command.extend([arg for directory in _private_dirs((workspace, *cli_directories, *private_targets))
                    for arg in ("--dir", str(directory))])
    _system_mounts(command)
    command += ["--ro-bind-data", "9", "/etc/resolv.conf"]
    _cli_mounts(command, cli)
    for directory in _readonly_ancestors((workspace,)):
        command += ["--chmod", "0555", str(directory)]
    for source, writable in state:
        target = PRIVATE_HOME / source.relative_to(home)
        command += ["--bind" if writable else "--ro-bind", str(source), str(target)]
    if kind == "agy":
        command += ["--chmod", "0555", str(PRIVATE_HOME / ".gemini")]
    command += ["--ro-bind", ".", str(workspace),
                "--chdir", str(workspace),
                "--setenv", "HOME", str(PRIVATE_HOME), "--setenv", "PATH", "/usr/bin:/bin",
                "--setenv", "TMPDIR", "/tmp", "--setenv", "CODEX_HOME", str(PRIVATE_HOME / ".codex")]
    for name in ("LANG", "LC_ALL", "TERM", "TZ", "USER"):
        if name in os.environ:
            command += ["--setenv", name, os.environ[name]]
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
        completed = subprocess.run(internet_only(argv), input=task.encode("utf-8") if kind == "opencode" else None,
                                   check=False)
        return completed.returncode
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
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
