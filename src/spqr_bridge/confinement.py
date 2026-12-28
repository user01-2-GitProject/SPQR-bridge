"""OS boundary for delegation-mode native workers."""

from __future__ import annotations

import os
import sys
import sysconfig
from pathlib import Path

from .bootstrap import _BOOTSTRAP, _KEYRING_FILTER, internet_only
from .config import AgentConfig
from .envpolicy import BASE_ALLOW, JOB_TOKEN, build_env
from .paths import paths_overlap

BWRAP = Path("/usr/bin/bwrap")
JOB_SOCKET = Path("/run/spqr-job/socket")
MCP_NAME = "spqr-bridge"
OMP_OVERLAY = "/run/spqr-omp-config.json"
PRIVATE_HOME = Path("/run/spqr-home")

_SYSTEM_PATHS = (
    "/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc/hosts",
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
            "--uid", str(os.getuid()), "--gid", str(os.getgid()),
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
    if agent.local_network:
        bind(Path("/etc/resolv.conf"), "/etc/resolv.conf", optional=True)
    else:
        args.extend(("--ro-bind-data", "9", "/etc/resolv.conf"))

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
    return args if agent.local_network else internet_only(args)
