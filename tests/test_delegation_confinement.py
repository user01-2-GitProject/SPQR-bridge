from __future__ import annotations

import json
import os
import socket
import subprocess
from pathlib import Path

import pytest

from spqr_bridge.adapters import build_invocation
from spqr_bridge.config import AgentConfig
from spqr_bridge.confinement import JOB_SOCKET, OMP_OVERLAY, confined_env, confinement_argv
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
