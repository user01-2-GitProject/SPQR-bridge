from __future__ import annotations

import json
import os
import sqlite3
import socket
import stat
import subprocess
from pathlib import Path

import pytest

from spqr_bridge.adapters import build_invocation
from spqr_bridge.config import AgentConfig
from spqr_bridge.confinement import (
    JOB_SOCKET, OMP_OVERLAY, add_omp_auth_snapshot, confined_env, confinement_argv,
    create_omp_auth_snapshot,
)
from spqr_bridge.envpolicy import JOB_TOKEN, build_env


def _run_sandbox(argv, **kwargs):
    result = subprocess.run(argv, text=True, capture_output=True, timeout=10, **kwargs)
    if (result.returncode
            and (result.stderr.startswith("bwrap: No permissions to create")
                 or result.stderr.startswith("bwrap: Creating new namespace failed")
                 or "Landlock ABI 9 required" in result.stderr)):
        pytest.skip(result.stderr.strip())
    assert result.returncode == 0, result.stderr
    return result


def _write_omp_db(path: Path) -> None:
    db = sqlite3.connect(path)
    db.executescript("""
    CREATE TABLE auth_schema_version (id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL);
    CREATE TABLE schema_version (version INTEGER NOT NULL);
    CREATE TABLE auth_credentials (
        id INTEGER PRIMARY KEY, provider TEXT NOT NULL, credential_type TEXT NOT NULL,
        data TEXT NOT NULL, salt TEXT, disabled_cause TEXT, identity_key TEXT,
        created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
    );
    CREATE TABLE auth_broker_local_providers (provider TEXT PRIMARY KEY, created_at INTEGER NOT NULL);
    CREATE TABLE user_secrets (name TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE cache (key TEXT PRIMARY KEY, value TEXT NOT NULL, expires_at INTEGER NOT NULL);
    CREATE TABLE sessions (id TEXT PRIMARY KEY, transcript TEXT NOT NULL);
    INSERT INTO auth_schema_version VALUES (1, 9);
    INSERT INTO schema_version VALUES (42);
    INSERT INTO auth_broker_local_providers VALUES ('google-antigravity', 1);
    INSERT INTO auth_credentials VALUES
        (1, 'google-antigravity', 'oauth', '{"access":"google-access","refresh":"google-refresh","email":"google@example.test"}', NULL, NULL, NULL, 1, 1),
        (2, 'anthropic', 'oauth', '{"access":"anthropic-access","refresh":"anthropic-refresh"}', NULL, NULL, NULL, 1, 1),
        (3, 'future-provider', 'oauth', '{"access":"future-access","refresh":"future-refresh"}', NULL, NULL, NULL, 1, 1),
        (4, 'openai', 'api_key', '{"key":"openai-key"}', NULL, NULL, NULL, 1, 1),
        (5, 'disabled', 'api_key', '{"key":"disabled-key"}', NULL, 'replaced', NULL, 1, 1);
    INSERT INTO user_secrets VALUES ('secret', 'do-not-copy');
    INSERT INTO cache VALUES ('cache-marker', 'do-not-copy', 1);
    INSERT INTO sessions VALUES ('session-marker', 'do-not-copy');
    """)
    db.commit()
    db.close()


def test_confined_worker_cannot_read_token_state_proc_or_write_read_only_workspace(tmp_path, monkeypatch):
    home = tmp_path / "host-home"
    secrets = [home / ".config/spqr/token", home / ".ssh/key", home / ".gnupg/key",
               tmp_path / "state/tmp/sibling/credential", tmp_path / "host-runtime/bus"]
    for secret in secrets:
        secret.parent.mkdir(parents=True, exist_ok=True)
        secret.write_text("decoy")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(secrets[-1].parent))
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", f"unix:path={secrets[-1]}")
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "permitted").write_text("workspace data")
    tool = AgentConfig(adapter="codex", binary=Path("/usr/bin/python3"))
    script = """
import ctypes, errno, os, stat, sys
from pathlib import Path

assert Path("permitted").read_text() == "workspace data"
for name in sys.argv[1:]:
    try:
        Path(name).read_bytes()
    except (FileNotFoundError, PermissionError):
        pass
    else:
        raise AssertionError(f"unexpected access to {name}")
try:
    Path("denied").write_text("unexpected access")
except OSError:
    pass
else:
    raise AssertionError("workspace was writable")
assert "DBUS_SESSION_BUS_ADDRESS" not in os.environ
assert "SPQR_DELEGATION_TOKEN" not in os.environ
assert Path(os.environ["CODEX_HOME"]).is_dir()
for directory in ("/run/spqr-home", "/run/spqr-runtime", "/run/spqr-seed"):
    assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700
system = ctypes.CDLL(None, use_errno=True)
seccomp = ctypes.CDLL("libseccomp.so.2")
for name in (b"keyctl", b"add_key", b"request_key"):
    number = seccomp.seccomp_syscall_resolve_name(name)
    assert number >= 0
    assert system.syscall(number, 0, 0, 0, 0, 0) == -1
    assert ctypes.get_errno() == errno.EPERM
"""
    with subprocess.Popen(["/usr/bin/sleep", "30"]) as host:
        argv = confinement_argv(tool, workspace, "read_only", protected=(tmp_path / "state",))
        argv += ["/run/spqr-bin/python3", "-I", "-c", script, *(str(path) for path in secrets),
                 f"/proc/{host.pid}/environ"]
        fd = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY)
        try:
            _run_sandbox(argv, cwd=f"/proc/self/fd/{fd}", env=confined_env(tmp_path, ["DBUS_SESSION_BUS_ADDRESS"]))
        finally:
            os.close(fd)
            host.terminate()


@pytest.mark.parametrize("local_network", [False, True])
def test_confined_worker_can_only_connect_to_its_job_socket(tmp_path, local_network):
    root = tmp_path
    workspace = root / "project"
    workspace.mkdir()
    endpoint = root / "delegation"
    exposed = workspace / "unrelated"
    abstract = f"\0spqr-decoy-{os.getpid()}"
    sockets = [socket.socket(socket.AF_UNIX) for _ in range(3)]
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    short = f"/proc/self/fd/{fd}"
    try:
        for sock, address in zip(sockets, (f"{short}/delegation", f"{short}/project/unrelated", abstract)):
            try:
                sock.bind(address)
            except PermissionError as exc:
                pytest.skip(f"host tool sandbox prohibits Unix socket bind: {exc}")
            sock.listen()
        endpoint.chmod(0o600)
        tool = AgentConfig(adapter="codex", binary=Path("/usr/bin/python3")).model_copy(
            update={"local_network": local_network})
        script = """
import socket, sys
with socket.socket(socket.AF_UNIX) as sock:
    sock.connect(sys.argv[1])
refused = PermissionError if sys.argv[4] == "True" else (PermissionError, ConnectionRefusedError)
for address, expected in ((sys.argv[2], PermissionError), ("\\0" + sys.argv[3], refused)):
    with socket.socket(socket.AF_UNIX) as sock:
        try:
            sock.connect(address)
        except expected:
            pass
        else:
            raise AssertionError(f"connected to unrelated socket {address!r}")
"""
        argv = confinement_argv(tool, workspace, "read_only", endpoint)
        argv += ["/run/spqr-bin/python3", "-I", "-c", script, str(JOB_SOCKET), str(exposed), abstract[1:],
                 str(local_network)]
        _run_sandbox(argv, cwd=workspace, env=confined_env(root, [], "test-credential"))
    finally:
        os.close(fd)
        for sock in sockets:
            sock.close()


def test_delegation_adapter_wiring_and_token_scrubbing(tmp_path, monkeypatch):
    tool = AgentConfig(adapter="codex", binary=Path("/bin/sh"))
    argv = build_invocation(tool, "test", None, tmp_path, "read_only", delegation=True,
                            bridge_socket=tmp_path / "endpoint").argv
    assert argv[0] == "/usr/bin/setpriv"
    assert "/usr/bin/pasta" in argv and "/usr/bin/bwrap" in argv
    assert any(config.startswith("mcp_servers.spqr-bridge.command=") for config in argv)
    assert any(config.startswith("mcp_servers.spqr-bridge.env_vars=") for config in argv)
    argv = build_invocation(tool, "test", None, tmp_path, "read_only", delegation=True).argv
    assert not any(config.startswith("mcp_servers.spqr-bridge.") for config in argv)
    monkeypatch.setenv(JOB_TOKEN, "inherited-token")
    assert JOB_TOKEN not in build_env(tmp_path, [JOB_TOKEN])
    assert JOB_TOKEN not in confined_env(tmp_path, [JOB_TOKEN])
    assert confined_env(tmp_path, [], "local-token")[JOB_TOKEN] == "local-token"


def test_confined_omp_loads_private_configuration_in_write_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    binary = tmp_path / "fake-omp"
    binary.write_text(f"""#!/bin/sh
set -eu
test ! -e "$PI_CODING_AGENT_DIR/mcp.json"
test ! -e /run/spqr-job/socket
case " $* " in
    *" --no-tools "*) ;;
    *) exit 3 ;;
esac
cat {OMP_OVERLAY}
printf '%s' changed > changed.txt
""")
    binary.chmod(0o700)
    tool = AgentConfig(adapter="omp", binary=binary, allow_write=True, sandbox=Path("/usr/bin/bwrap"))
    invocation = build_invocation(tool, "test", None, workspace, "write", delegation=True)
    result = _run_sandbox(invocation.argv, cwd=workspace, env=confined_env(tmp_path, []))
    assert json.loads(result.stdout) == {"mcp": {"enableProjectConfig": False, "shared": False}}
    assert (workspace / "changed.txt").read_text() == "changed"


@pytest.mark.parametrize("local_network,expected", [(False, "blocked"), (True, "connected")])
def test_confined_worker_reaches_local_services_only_when_allowed(tmp_path, local_network, expected):
    tool = AgentConfig(adapter="codex", binary=Path("/usr/bin/python3")).model_copy(
        update={"local_network": local_network})
    script = """
import socket, sys
try:
    socket.create_connection(("127.0.0.1", int(sys.argv[1])), 1).close()
    print("connected")
except OSError:
    print("blocked")
"""
    with socket.create_server(("127.0.0.1", 0)) as server:
        argv = confinement_argv(tool, tmp_path / "project", "read_only")
        argv += ["/run/spqr-bin/python3", "-I", "-c", script, str(server.getsockname()[1])]
        (tmp_path / "project").mkdir()
        result = _run_sandbox(argv, cwd=tmp_path / "project", env=confined_env(tmp_path, []))
    assert result.stdout.strip() == expected


def test_private_worker_directories_request_mode_0700(tmp_path):
    tool = AgentConfig(adapter="codex", binary=Path("/usr/bin/python3"))
    argv = confinement_argv(tool, tmp_path, "read_only")
    for path in ("/run/spqr-home", "/run/spqr-runtime", "/run/spqr-seed"):
        index = argv.index(path)
        assert argv[index - 3:index] == ["--perms", "0700", "--dir"]


def test_keyring_filter_is_loaded_and_inherited_across_exec():
    import sys

    from spqr_bridge.confinement import _KEYRING_FILTER

    probe = r"""
import ctypes, errno
from pathlib import Path

def filters():
    return int(next(line.split()[1] for line in Path("/proc/self/status").read_text().splitlines()
                    if line.startswith("Seccomp_filters:")))

assert filters() == int(sys.argv[1]) + 1
lib = ctypes.CDLL("libseccomp.so.2")
system = ctypes.CDLL(None, use_errno=True)
for name in (b"keyctl", b"add_key", b"request_key"):
    number = lib.seccomp_syscall_resolve_name(name)
    assert number >= 0
    assert system.syscall(number, 0, 0, 0, 0, 0) == -1
    assert ctypes.get_errno() == errno.EPERM
"""
    bootstrap = "import ctypes, errno, os, sys\n" + _KEYRING_FILTER + """
from pathlib import Path
before = next(line.split()[1] for line in Path("/proc/self/status").read_text().splitlines()
              if line.startswith("Seccomp_filters:"))
assert ctypes.CDLL(None).prctl(38, 1, 0, 0, 0) == 0  # PR_SET_NO_NEW_PRIVS
deny_keyring_syscalls()
os.execv(sys.executable, [sys.executable, "-I", "-c", "import sys\\n" + sys.argv[1], before])
"""
    result = subprocess.run([sys.executable, "-I", "-c", bootstrap, probe],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert "DeprecationWarning" not in result.stderr


@pytest.mark.parametrize("access, expected", [
    ("read_only", "read,bash,grep,glob,todo"),
    ("write", "read,bash,grep,glob,todo,edit,write,ast_edit"),
])
def test_confined_omp_keeps_builtins_with_or_without_job_mcp(tmp_path, access, expected):
    agent = AgentConfig(adapter="omp", binary=Path("/bin/sh"), allow_write=True,
                        sandbox=Path("/usr/bin/bwrap"))
    for endpoint in (tmp_path / "endpoint", None):
        argv = build_invocation(agent, "test", None, tmp_path, access, delegation=True,
                                bridge_socket=endpoint).argv
        assert argv[argv.index("--tools") + 1] == expected
        if endpoint:
            assert argv[argv.index("--only-mcp") + 1] == "spqr-bridge"
            assert "--no-tools" not in argv
        else:
            assert "--no-tools" in argv
            assert "--only-mcp" not in argv


def test_ordinary_confined_omp_keeps_tools_and_passthrough_names(tmp_path, monkeypatch):
    monkeypatch.setenv("KEPT_BY_OPERATOR", "present")
    workspace = tmp_path / "project"
    workspace.mkdir()
    binary = tmp_path / "fake-omp"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o700)
    agent = AgentConfig(adapter="omp", binary=binary, sandbox=Path("/usr/bin/bwrap"),
                        env_passthrough=["KEPT_BY_OPERATOR"])
    argv = build_invocation(agent, "test", None, workspace, "read_only").argv
    assert argv[0] == "/usr/bin/setpriv"
    assert "/usr/bin/pasta" in argv
    assert "--no-tools" not in argv
    assert "--tools" not in argv
    assert confined_env(tmp_path, agent.env_passthrough)["KEPT_BY_OPERATOR"] == "present"


@pytest.mark.parametrize("delegation", [False, True])
def test_ordinary_confined_omp_hides_home_and_socket_and_scopes_workspace(tmp_path, monkeypatch, delegation):
    home = tmp_path / "host-home"
    (home / ".omp/agent").mkdir(parents=True)
    _write_omp_db(home / ".omp/agent/agent.db")
    (home / ".claude").mkdir()
    (home / ".claude/login").write_text("other-login-marker")
    (home / ".config/gh").mkdir(parents=True)
    (home / ".config/gh/hosts.yml").write_text("other-service-marker")
    runtime = home / "runtime"
    runtime.mkdir()
    host_socket = runtime / "session.sock"
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(host_socket))
    listener.listen()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(home / ".omp/agent"))
    workspace = tmp_path / "project"
    workspace.mkdir()
    tcp = socket.create_server(("127.0.0.1", 0))
    binary = tmp_path / "fake-omp"
    binary.write_text("""#!/usr/bin/python3
import os
import socket
from pathlib import Path

def read(path):
    try:
        return Path(path).read_text()
    except OSError:
        return "blocked"

import sqlite3
db = sqlite3.connect(os.environ["PI_CODING_AGENT_DIR"] + "/agent.db")
print("omp=" + str(db.execute("SELECT count(*) FROM auth_credentials").fetchone()[0]))
db.close()
print("claude=" + read(os.environ["HOST_CLAUDE"]))
print("gh=" + read(os.environ["HOST_GH"]))
try:
    with socket.socket(socket.AF_UNIX) as sock:
        sock.connect(os.environ["HOST_SOCKET"])
except OSError:
    print("unix=blocked")
else:
    print("unix=connected")
try:
    with socket.create_connection(("127.0.0.1", int(os.environ["TCP_PORT"])), 1):
        print("tcp=connected")
except OSError:
    print("tcp=blocked")
try:
    Path("created.txt").write_text("created")
except OSError:
    print("workspace=blocked")
else:
    print("workspace=written")
""")
    binary.chmod(0o700)
    monkeypatch.setenv("HOST_SOCKET", str(host_socket))
    monkeypatch.setenv("TCP_PORT", str(tcp.getsockname()[1]))
    try:
        for access, expected in (("read_only", "blocked"), ("write", "written")):
            agent = AgentConfig(adapter="omp", binary=binary, sandbox=Path("/usr/bin/bwrap"),
                                allow_write=True, local_network=True,
                                env_passthrough=["HOST_SOCKET", "TCP_PORT", "HOST_CLAUDE", "HOST_GH"])
            monkeypatch.setenv("HOST_CLAUDE", str(home / ".claude/login"))
            monkeypatch.setenv("HOST_GH", str(home / ".config/gh/hosts.yml"))
            snapshot = tmp_path / f"snapshot-{access}-{delegation}.db"
            assert create_omp_auth_snapshot(home / ".omp/agent/agent.db", snapshot) == snapshot
            assert stat.S_IMODE(snapshot.stat().st_mode) == 0o600
            argv = add_omp_auth_snapshot(
                build_invocation(agent, "test", None, workspace, access, delegation=delegation).argv,
                snapshot,
            )
            result = subprocess.run(argv, cwd=workspace, env=confined_env(tmp_path, agent.env_passthrough),
                                    capture_output=True, text=True, timeout=10)
            if "Failed to open() /dev/net/tun" in result.stderr:
                pytest.skip(result.stderr.strip())
            assert result.returncode == 0, result.stderr
            output = result.stdout
            assert "omp=4" in output
            assert "claude=blocked" in output
            assert "gh=blocked" in output
            assert "unix=blocked" in output
            assert "tcp=connected" in output
            assert f"workspace={expected}" in output
            filtered = sqlite3.connect(snapshot)
            assert filtered.execute("SELECT count(*) FROM auth_credentials").fetchone()[0] == 4
            credentials = filtered.execute(
                "SELECT provider, data FROM auth_credentials ORDER BY id"
            ).fetchall()
            assert json.loads(credentials[0][1])["refresh"] == "google-refresh"
            assert all("refresh" not in json.loads(data) for provider, data in credentials[1:3])
            assert [row[0] for row in credentials] == ["google-antigravity", "anthropic", "future-provider", "openai"]
            assert filtered.execute("SELECT count(*) FROM auth_broker_local_providers").fetchone()[0] == 1
            assert filtered.execute("SELECT count(*) FROM schema_version").fetchone()[0] == 1
            assert filtered.execute("SELECT count(*) FROM user_secrets").fetchone()[0] == 0
            assert filtered.execute("SELECT count(*) FROM cache").fetchone()[0] == 0
            assert filtered.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
            assert filtered.execute("PRAGMA freelist_count").fetchone()[0] == 0
            filtered.close()
            (workspace / "created.txt").unlink(missing_ok=True)
    finally:
        tcp.close()
        listener.close()


def test_omp_auth_snapshot_fails_closed_for_missing_schema(tmp_path):
    assert create_omp_auth_snapshot(tmp_path / "missing.db", tmp_path / "missing-copy.db") is None
    source = tmp_path / "unknown.db"
    db = sqlite3.connect(source)
    db.execute("CREATE TABLE unrelated (value TEXT)")
    db.execute("INSERT INTO unrelated VALUES ('not a login')")
    db.commit()
    db.close()
    with pytest.raises(RuntimeError, match="unrecognised OMP login database schema"):
        create_omp_auth_snapshot(source, tmp_path / "unknown-copy.db")
    assert not (tmp_path / "unknown-copy.db").exists()


def test_omp_auth_snapshot_reads_committed_wal_without_writing_source(tmp_path):
    source = tmp_path / "wal.db"
    _write_omp_db(source)
    live = sqlite3.connect(source)
    live.execute("PRAGMA journal_mode = WAL")
    live.execute("PRAGMA wal_autocheckpoint = 0")
    live.execute(
        "INSERT INTO auth_credentials VALUES "
        "(6, 'wal-provider', 'api_key', '{\"key\":\"wal-key\"}', NULL, NULL, NULL, 1, 1)"
    )
    live.execute("CREATE TABLE stage1_outputs (raw_memory TEXT)")
    live.executemany("INSERT INTO stage1_outputs VALUES (?)", [("private-memory " * 40,)] * 200)
    live.commit()
    snapshot = tmp_path / "wal-copy.db"
    try:
        create_omp_auth_snapshot(source, snapshot)
        filtered = sqlite3.connect(snapshot)
        assert filtered.execute("SELECT count(*) FROM auth_credentials").fetchone()[0] == 5
        assert filtered.execute("SELECT count(*) FROM cache").fetchone()[0] == 0
        filtered.close()
        assert b"private-memory" in source.read_bytes() + Path(f"{source}-wal").read_bytes()
        assert b"private-memory" not in snapshot.read_bytes()
    finally:
        live.close()


def test_ordinary_confined_omp_uses_internet_only_for_local_tcp(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    binary = tmp_path / "fake-omp"
    binary.write_text("""#!/usr/bin/python3
import socket
import sys
try:
    socket.create_connection(("127.0.0.1", int(sys.argv[-1])), 1)
except OSError:
    print("tcp=blocked")
else:
    print("tcp=connected")
""")
    binary.chmod(0o700)
    with socket.create_server(("127.0.0.1", 0)) as listener:
        agent = AgentConfig(adapter="omp", binary=binary, sandbox=Path("/usr/bin/bwrap"))
        argv = build_invocation(agent, "test", None, workspace, "read_only").argv
        result = subprocess.run(argv + [str(listener.getsockname()[1])], cwd=workspace,
                                env=confined_env(tmp_path, []), capture_output=True, text=True, timeout=10)
        if "Failed to open() /dev/net/tun" in result.stderr:
            pytest.skip(result.stderr.strip())
        assert result.returncode == 0, result.stderr
        assert "tcp=blocked" in result.stdout
