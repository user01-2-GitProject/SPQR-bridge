"""OS boundary for delegation-mode native workers."""

from __future__ import annotations

import json
import os
import sqlite3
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
OMP_AUTH_DEST = "/run/spqr-seed/.omp@agent@agent.db"
PRIVATE_HOME = Path("/run/spqr-home")

_SYSTEM_PATHS = (
    "/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc/hosts",
    "/etc/nsswitch.conf", "/etc/passwd", "/etc/group", "/etc/ld.so.cache", "/etc/localtime",
    "/etc/ssl/certs", "/etc/ssl/cert.pem", "/etc/ssl/openssl.cnf", "/etc/ca-certificates", "/etc/pki",
)
_RESERVED = tuple(map(Path, ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/proc", "/dev", "/run", "/sys")))
_AUTH_COLUMNS = {"id", "provider", "credential_type", "data", "salt", "disabled_cause",
                 "identity_key", "account_id", "email", "created_at", "updated_at"}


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


def _quoted_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def create_omp_auth_snapshot(source: Path, target: Path) -> Path | None:
    if not source.exists():
        return None
    if not source.is_file():
        raise RuntimeError("OMP login database is not a regular file")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    source_db = target_db = None
    complete = False
    try:
        source_db = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
        source_db.execute("PRAGMA query_only = ON")
        if source_db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError("OMP login database failed integrity checking")
        tables = {
            row[0]: row[1]
            for row in source_db.execute(
                "SELECT name, type FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
            )
            if row[1] == "table"
        }
        if "auth_credentials" not in tables or "auth_schema_version" not in tables:
            raise RuntimeError("unrecognised OMP login database schema")
        columns = [row[1] for row in source_db.execute("PRAGMA table_info(auth_credentials)")]
        if not {"id", "provider", "credential_type", "data"}.issubset(columns):
            raise RuntimeError("unrecognised OMP credentials schema")
        if set(columns) - _AUTH_COLUMNS:
            raise RuntimeError("unrecognised OMP credentials schema")
        source_db.row_factory = sqlite3.Row
        credential_rows = list(source_db.execute("SELECT * FROM \"auth_credentials\""))
        target_db = sqlite3.connect(target)
        source_db.backup(target_db)
        source_db.close()
        source_db = None
        keep = {name for name in tables if name.startswith("auth_") or name.endswith("schema_version")}
        for name in tables:
            if name not in keep:
                target_db.execute(f"DELETE FROM {_quoted_identifier(name)}")
        target_db.execute("DELETE FROM \"auth_credentials\"")
        for row in credential_rows:
            if "disabled_cause" in columns and row["disabled_cause"] is not None:
                continue
            if "salt" in columns and row["salt"] is not None:
                raise RuntimeError("OMP login database uses unsupported encrypted credentials")
            provider = row["provider"]
            credential_type = row["credential_type"]
            data = row["data"]
            if credential_type not in ("api_key", "oauth") or not isinstance(data, str):
                raise RuntimeError("unrecognised OMP credential format")
            if credential_type == "oauth":
                try:
                    payload = json.loads(data)
                except (TypeError, ValueError):
                    raise RuntimeError("unrecognised OMP OAuth credential format") from None
                if not isinstance(payload, dict):
                    raise RuntimeError("unrecognised OMP OAuth credential format")
                if provider != "google-antigravity":
                    for key in ("refresh", "refresh_token", "refreshToken"):
                        payload.pop(key, None)
                data = json.dumps(payload, separators=(",", ":"))
            values = [data if name == "data" else row[name] for name in columns]
            placeholders = ",".join("?" for _ in values)
            target_db.execute(
                f"INSERT INTO \"auth_credentials\" ({','.join(_quoted_identifier(name) for name in columns)}) "
                f"VALUES ({placeholders})", values)
        target_db.commit()
        target_db.execute("PRAGMA journal_mode = DELETE")
        target_db.execute("VACUUM")
        target_db.close()
        target_db = None
        os.chmod(target, 0o600)
        complete = True
        return target
    except (OSError, sqlite3.Error) as exc:
        raise RuntimeError("could not read OMP login database") from exc
    finally:
        if source_db is not None:
            source_db.close()
        if target_db is not None:
            target_db.close()
        if target.exists() and not complete:
            try:
                target.unlink()
            except OSError:
                pass


def add_omp_auth_snapshot(argv: list[str], snapshot: Path | None) -> list[str]:
    if snapshot is None:
        return argv
    start = argv.index(str(BWRAP))
    marker = argv.index("--", start)
    return [*argv[:marker], "--ro-bind", str(snapshot), OMP_AUTH_DEST, *argv[marker:]]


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
