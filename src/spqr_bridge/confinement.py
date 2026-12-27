"""OS boundary for delegation-mode native workers."""

from __future__ import annotations

import os
import sys
import sysconfig
from pathlib import Path

from .config import AgentConfig
from .envpolicy import BASE_ALLOW, JOB_TOKEN, build_env
from .paths import paths_overlap

BWRAP = Path("/usr/bin/bwrap")
JOB_SOCKET = Path("/run/spqr-job/socket")
MCP_NAME = "spqr-bridge"
OMP_OVERLAY = "/run/spqr-omp-config.json"
PRIVATE_HOME = Path("/run/spqr-home")

_KEYRING_FILTER = r"""
def deny_keyring_syscalls():
    seccomp = ctypes.CDLL("libseccomp.so.2")
    seccomp.seccomp_init.argtypes = (ctypes.c_uint32,)
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_syscall_resolve_name.argtypes = (ctypes.c_char_p,)
    seccomp.seccomp_rule_add.argtypes = (
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint,
    )
    seccomp.seccomp_load.argtypes = (ctypes.c_void_p,)
    seccomp.seccomp_release.argtypes = (ctypes.c_void_p,)
    seccomp.seccomp_release.restype = None
    context = seccomp.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    if not context:
        raise RuntimeError("confinement unavailable: seccomp initialization failed")
    try:
        deny = 0x00050000 | errno.EPERM  # SCMP_ACT_ERRNO(EPERM)
        for name in (b"keyctl", b"add_key", b"request_key"):
            number = seccomp.seccomp_syscall_resolve_name(name)
            if number < 0 or seccomp.seccomp_rule_add(context, deny, number, 0) != 0:
                raise RuntimeError("confinement unavailable: seccomp keyring rule failed")
        if seccomp.seccomp_load(context) != 0:
            raise RuntimeError("confinement unavailable: seccomp load failed")
    finally:
        seccomp.seccomp_release(context)
"""

# Run from the system interpreter in isolated mode, before loading any worker code.
# Landlock ABI 9 restricts even pathname Unix sockets accidentally exposed by a mount.
_BOOTSTRAP = r"""
import ctypes
import errno
import json
import os
import platform
import shutil
import stat
import sys
from pathlib import Path

for name in os.listdir("/proc/self/fd"):
    if int(name) > 2:
        try:
            os.close(int(name))
        except OSError:
            pass  # The descriptor used to list /proc/self/fd is already closed.

system = ctypes.CDLL(None, use_errno=True)
if platform.machine() not in ("x86_64", "aarch64"):
    raise SystemExit("confinement unavailable: unsupported Landlock syscall architecture")
if system.syscall(444, 0, 0, 1) < 9:
    raise SystemExit("confinement unavailable: Landlock ABI 9 required")

def checked(result):
    if result < 0:
        raise OSError(ctypes.get_errno(), "Landlock setup failed")
    return result

resolve_unix = 1 << 16
abstract_unix_and_signal = 3
ruleset = (ctypes.c_uint64 * 3)(resolve_unix, 0, abstract_unix_and_signal)
fd = checked(system.syscall(444, ctypes.byref(ruleset), ctypes.sizeof(ruleset), 0))
socket = Path("/run/spqr-job/socket")
if socket.exists():
    info = socket.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SystemExit("confinement unavailable: invalid job socket")
    class PathRule(ctypes.Structure):
        _pack_ = 1
        _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]
    directory = os.open(socket.parent, os.O_PATH | os.O_DIRECTORY)
    rule = PathRule(resolve_unix, directory)
    checked(system.syscall(445, fd, 1, ctypes.byref(rule), 0))
    os.close(directory)
checked(system.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
checked(system.syscall(446, fd, 0))
os.close(fd)

""" + _KEYRING_FILTER + r"""
deny_keyring_syscalls()

os.umask(0o077)
Path(os.environ["CODEX_HOME"]).mkdir(parents=True, exist_ok=True)
configuration = sys.argv[1]
if configuration == "omp":
    Path("/run/spqr-omp-config.json").write_text('{"mcp":{"enableProjectConfig":false,"shared":false}}')
    if socket.exists():
        agent_dir = Path(os.environ["PI_CODING_AGENT_DIR"])
        agent_dir.mkdir(parents=True, exist_ok=True)
        executable = sys.argv[2]
        loader = sys.argv[3]
        server = {"command": executable, "args": ["-I", "-c", loader, "--socket", str(socket)]}
        (agent_dir / "mcp.json").write_text(json.dumps({"mcpServers": {"spqr-bridge": server}}))
command_at = 4 if configuration == "omp" else 2
for seed in Path("/run/spqr-seed").iterdir():
    destination = Path(os.environ["HOME"]) / seed.name.replace("@", "/")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(seed, destination)
os.execv(sys.argv[command_at], sys.argv[command_at:])
"""

_SYSTEM_PATHS = (
    "/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc/hosts", "/etc/resolv.conf",
    "/etc/nsswitch.conf", "/etc/passwd", "/etc/group", "/etc/ld.so.cache", "/etc/localtime",
    "/etc/ssl/certs", "/etc/ssl/cert.pem", "/etc/ssl/openssl.cnf", "/etc/ca-certificates", "/etc/pki",
)
_RESERVED = tuple(map(Path, ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/proc", "/dev", "/run", "/sys")))


def confined_env(tmp: Path, passthrough: list[str], token: str | None = None) -> dict[str, str]:
    # Dynamic loaders and interpreters must load their code after the namespace is in place.
    blocked = ("LD_", "DYLD_", "PYTHON", "PERL", "RUBY", "BASH", "DBUS_", "SYSTEMD_")
    names = [name for name in passthrough
             if name not in (*BASE_ALLOW, "ENV", "GCONV_PATH", "GLIBC_TUNABLES", JOB_TOKEN)
             and not name.startswith(blocked)]
    env = build_env(tmp, names)
    env.update(PATH="/usr/bin:/bin", HOME=str(PRIVATE_HOME), TMPDIR="/tmp",
               CODEX_HOME=str(PRIVATE_HOME / ".codex"), PI_CODING_AGENT_DIR=str(PRIVATE_HOME / ".omp/agent"))
    for name in ("CONFIG", "DATA", "STATE", "CACHE"):
        env[f"XDG_{name}_HOME"] = str(PRIVATE_HOME / f".{name.lower()}")
    env["XDG_RUNTIME_DIR"] = "/run/spqr-runtime"
    if token is not None:
        env[JOB_TOKEN] = token
    return env


def mcp_argv() -> list[str]:
    executable = Path(sys._base_executable).resolve()
    loader = ("import sys; sys.path[:0] = ['/run/spqr-deps', '/run/spqr-lib']; "
              "from spqr_bridge.delegation_ipc import main; main()")
    return [str(executable), "-I", "-c", loader, "--socket", str(JOB_SOCKET)]


def confinement_argv(agent: AgentConfig, workspace: Path, access: str,
                     bridge_socket: Path | None = None,
                     protected: tuple[Path, ...] = ()) -> list[str]:
    home = Path.home()
    xdg_config = Path(os.environ.get("XDG_CONFIG_HOME", str(home / ".config")))
    protected = tuple(p.resolve() for p in (*protected, home / ".config/spqr", xdg_config / "spqr",
                                           home / ".ssh", home / ".gnupg", *agent.sandbox_hide))
    if workspace == Path("/tmp") or any(paths_overlap(workspace, p) for p in (*protected, *_RESERVED)):
        raise ValueError("workspace overlaps a protected confinement path")
    for name in ("DBUS_SESSION_BUS_ADDRESS", "DBUS_SYSTEM_BUS_ADDRESS"):
        if any(address.startswith(("tcp:", "nonce-tcp:"))
               for address in os.environ.get(name, "").split(";")):
            raise ValueError("confinement unavailable with a TCP D-Bus address")

    args = [str(BWRAP), "--unshare-all", "--unshare-user", "--share-net", "--die-with-parent", "--new-session",
            "--cap-drop", "ALL", "--proc", "/proc", "--dev", "/dev",
            "--tmpfs", "/tmp", "--tmpfs", "/run",
            "--perms", "0700", "--dir", str(PRIVATE_HOME),
            "--perms", "0700", "--dir", "/run/spqr-runtime",
            "--perms", "0700", "--dir", "/run/spqr-seed"]

    def bind(source: Path, dest: Path | str, *, optional: bool = False) -> None:
        if optional and not source.exists():
            return
        real = source.resolve(strict=True)
        if any(paths_overlap(real, path) for path in protected):
            raise ValueError("worker runtime overlaps a protected confinement path")
        args.extend(("--ro-bind", str(real), str(dest)))

    for name in _SYSTEM_PATHS:
        source = Path(name)
        if source.is_symlink() and name in ("/bin", "/sbin", "/lib", "/lib64"):
            args.extend(("--symlink", os.readlink(source), name))
        else:
            bind(source, name, optional=True)

    if agent.adapter == "codex":
        auth_home = Path(os.environ.get("CODEX_HOME", str(home / ".codex")))
        bind(auth_home / "auth.json", "/run/spqr-seed/.codex@auth.json", optional=True)
    if agent.adapter == "omp":
        omp_dir = Path(os.environ.get("PI_CODING_AGENT_DIR", str(home / ".omp/agent")))
        for name in ("agent.db", "agent.db-wal"):
            bind(omp_dir / name, f"/run/spqr-seed/.omp@agent@{name}", optional=True)
        bind(home / ".omp/natives", PRIVATE_HOME / ".omp/natives", optional=True)

    if bridge_socket is not None:
        args.extend(("--ro-bind", str(bridge_socket), str(JOB_SOCKET)))
        prefix = Path(sys.base_prefix).resolve()
        if not prefix.is_relative_to(Path("/usr")):
            bind(prefix, prefix)
        bind(Path(sysconfig.get_path("purelib")), "/run/spqr-deps")
        bind(Path(__file__).parent, "/run/spqr-lib/spqr_bridge")
    bind(agent.binary, "/run/spqr-bin/" + agent.binary.name)
    args.extend(("--bind" if access == "write" else "--ro-bind", ".", str(workspace),
                 "--chdir", str(workspace), "--", "/usr/bin/python3", "-I", "-S", "-c",
                 _BOOTSTRAP, "omp" if agent.adapter == "omp" else ""))
    if agent.adapter == "omp":
        command = mcp_argv()
        args.extend((command[0], command[3]))
    return args
