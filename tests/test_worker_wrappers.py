import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent
WRAPPERS = {
    "opencode": ROOT / "scripts" / "opencode-agent.py",
    "agy": ROOT / "scripts" / "agy-agent.py",
}


def fake_cli(directory: Path, name: str) -> Path:
    path = directory / name
    (directory / f"{name}.sibling").write_text("loaded")
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, resource, socket, sys\n"
        "from pathlib import Path\n"
        "probe = json.loads(Path(__file__).with_name('probe.json').read_text())\n"
        "task = sys.stdin.read()\n"
        "def write_marker(path):\n"
        "    if not path:\n"
        "        return 'not-requested'\n"
        "    try:\n"
        "        Path(path).write_text('no')\n"
        "        return 'wrote'\n"
        "    except OSError:\n"
        "        return 'blocked'\n"
        "outside = write_marker(probe.get('WRITE_OUTSIDE'))\n"
        "workspace = write_marker(probe.get('WORKSPACE_MARKER'))\n"
        "root_writable = os.access('/', os.W_OK)\n"
        "try:\n"
        "    visible_home_secret = Path(probe['HOME_SECRET']).read_text()\n"
        "except OSError:\n"
        "    visible_home_secret = 'blocked'\n"
        "try:\n"
        "    run_visible = Path(probe['HOST_RUNTIME_MARKER']).exists()\n"
        "except OSError:\n"
        "    run_visible = False\n"
        "try:\n"
        "    with socket.socket(socket.AF_UNIX) as sock:\n"
        "        sock.connect(probe['SOCKET_PATH'])\n"
        "    socket_result = 'connected'\n"
        "except OSError:\n"
        "    socket_result = 'blocked'\n"
        "def reach(host, port):\n"
        "    try:\n"
        "        socket.create_connection((host, port), 1).close()\n"
        "        return 'connected'\n"
        "    except OSError:\n"
        "        return 'blocked'\n"
        "network = {host: reach(host, probe['PORT']) for host in probe['HOSTS']}\n"
        "if probe.get('SLEEP'):\n"
        "    import subprocess, time\n"
        "    subprocess.Popen(['/usr/bin/sleep', probe['SLEEP']], start_new_session=True, stdin=subprocess.DEVNULL)\n"
        "    time.sleep(60)\n"
        "xdg_home = any(name.startswith('XDG_') and name.endswith('_HOME') for name in os.environ)\n"
        "home = __import__('pathlib').Path.home()\n"
        "sibling = Path(__file__).with_name(Path(__file__).name + '.sibling').read_text()\n"
        "state = home / ('.gemini/sessions/state-marker' if (home / '.gemini').is_dir() else '.local/share/opencode/state-marker')\n"
        "config_path = home / ('.gemini/config-marker' if (home / '.gemini').is_dir() else '.config/opencode/config-marker')\n"
        "data_path = home / ('.gemini/sessions/data-marker' if (home / '.gemini').is_dir() else '.local/share/opencode/data-marker')\n"
        "state_result = write_marker(state)\n"
        "config = write_marker(config_path)\n"
        "data = write_marker(data_path)\n"
        "home_text = ' '.join(p.read_text(errors='replace') for p in home.rglob('*') if p.is_file())\n"
        "print(json.dumps({'network': network, 'resolver': Path('/etc/resolv.conf').read_text(), 'uid': os.getuid(), 'env': sorted(os.environ), 'core': resource.getrlimit(resource.RLIMIT_CORE), 'ipc': os.readlink('/proc/self/ns/ipc'), 'home_text': home_text, 'argv': sys.argv[1:], 'argv0': sys.argv[0], 'cwd': os.getcwd(), 'task': task,\n"
        "    'outside': outside, 'workspace': workspace, 'root_writable': root_writable, 'config': config, 'data': data,\n"
        "    'home_secret': visible_home_secret, 'run_visible': run_visible, 'socket': socket_result,\n"
        "    'xdg_home': xdg_home, 'sibling': sibling,\n"
        "    'state': state_result}))\n"
    )
    path.chmod(0o700)
    return path


def run_wrapper(tmp_path: Path, kind: str, prompt: str, *, outside: Path | None = None,
                missing_bwrap: bool = False, home: Path | None = None,
                workspace: Path | None = None, socket_path: Path | None = None,
                workspace_marker: Path | None = None, root_marker: Path | None = None,
                home_secret: Path | None = None, cli_dir: Path | None = None,
                login_items: tuple[str, ...] = ("/org/freedesktop/secrets/collection/test/1",),
                hosts: tuple[str, ...] = (), port: int = 0, sleep: str = "",
                ) -> subprocess.CompletedProcess[str] | subprocess.Popen[bytes]:
    home = home or tmp_path / "home"
    workspace = workspace or tmp_path / "workspace"
    bin_dir = cli_dir or tmp_path / "bin"
    home.mkdir(parents=True, exist_ok=True)
    workspace.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)
    if kind == "opencode":
        for relative in (".config/opencode", ".local/share/opencode", ".cache/opencode"):
            (home / relative).mkdir(parents=True, exist_ok=True)
        state_marker = home / ".local/share/opencode/state-marker"
        config_marker = home / ".config/opencode/config-marker"
        data_marker = state_marker
    else:
        for relative in (".gemini", ".gemini/sessions", ".gemini/tmp"):
            (home / relative).mkdir(parents=True, exist_ok=True)
        state_marker = home / ".gemini/sessions/state-marker"
        config_marker = home / ".gemini/config-marker"
        data_marker = state_marker
    fake_cli(bin_dir, kind)
    busctl = bin_dir / "busctl"
    busctl.write_text("#!/bin/sh\n"
                      'case "$*" in *"SearchItems a{ss} 2 service gemini username antigravity") ;; *) exit 1 ;; esac\n'
                      f"echo '{json.dumps({'data': [login_items, []]})}'\n")
    busctl.chmod(0o700)
    path_parts = [str(bin_dir)]
    if not missing_bwrap:
        path_parts.append("/usr/bin")
    env = {**os.environ, "HOME": str(home), "PATH": os.pathsep.join(path_parts), "FAKE_API_KEY": "fake-secret"}
    probe = {
           "HOSTS": hosts, "PORT": port, "SLEEP": sleep,
           "HOST_RUNTIME_MARKER": os.environ["XDG_RUNTIME_DIR"],
           "HOME_SECRET": str(home_secret or home / ".secret"),
           "SOCKET_PATH": str(socket_path or tmp_path / "missing.sock"),
           "WORKSPACE_MARKER": str(workspace_marker or workspace / "workspace-marker")}
    if outside is not None:
        probe["WRITE_OUTSIDE"] = str(outside)
    (bin_dir / "probe.json").write_text(json.dumps(probe))
    argv = [sys.executable, str(WRAPPERS[kind])]
    if sleep:
        wrapper = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, cwd=workspace, env=env, start_new_session=True)
        wrapper.stdin.write(prompt.encode())
        wrapper.stdin.close()
        return wrapper
    return subprocess.run(argv, input=prompt, text=True, capture_output=True, cwd=workspace, env=env, check=False)


@pytest.mark.parametrize("kind", ["opencode", "agy"])
def test_wrapper_passes_prompt_and_keeps_flag_like_text(tmp_path, kind):
    prompt = "--do-not-parse-this\nread the workspace"
    result = run_wrapper(tmp_path, kind, prompt)
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    if kind == "opencode":
        assert output["task"] == prompt
        assert output["argv"][:2] == ["run", "--standalone"]
    else:
        assert output["argv"][:5] == ["--no-server", "--model", "gemini-4-hydrogen-high", "--sandbox", "--settings"]
        assert output["argv"][output["argv"].index("--print") + 1] == prompt


@pytest.mark.parametrize("kind", ["opencode", "agy"])
def test_wrapper_allows_cli_state_but_blocks_host_write(tmp_path, kind):
    with tempfile.TemporaryDirectory(dir=ROOT) as location:
        base = Path(location)
        outside = base / "outside.txt"
        result = run_wrapper(base, kind, "inspect", outside=outside)
        leftovers = [str(path) for path in (base / "home").rglob("*") if path.is_file()]
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output["outside"] == "blocked"
    assert output["state"] == "wrote"
    assert output["data"] == "wrote"
    assert not outside.exists()
    assert leftovers == []


@pytest.mark.parametrize("kind", ["opencode", "agy"])
def test_wrapper_hides_host_run_and_home_and_keeps_mounts_read_only(tmp_path, kind):
    with tempfile.TemporaryDirectory(dir=ROOT) as location:
        base = Path(location)
        home = base / "host-home"
        workspace = base / "workspace"
        home.mkdir()
        workspace.mkdir()
        secret = home / ".config" / "opencode" / "service.json"
        secret.parent.mkdir(parents=True)
        secret.write_text("fake-secret")
        result = run_wrapper(base, kind, "inspect", home=home, workspace=workspace,
                             home_secret=secret, workspace_marker=workspace / "marker",
                             root_marker=base / "root-marker")
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output["home_secret"] == "blocked"
    assert output["run_visible"] is False
    assert output["workspace"] == "blocked"
    assert output["root_writable"] is False
    assert output["xdg_home"] is False
    assert output["sibling"] == "loaded"
    assert output["argv0"].endswith(f"/bin/{kind}")


@pytest.mark.parametrize("kind", ["opencode", "agy"])
def test_wrapper_refuses_workspace_overlapping_home_protected_paths(tmp_path, kind):
    home = tmp_path / "home"
    home.mkdir()
    for relative in (".config", ".local", ".cache", ".gemini", ".ssh", ".gnupg"):
        (home / relative).mkdir(parents=True)
    result = run_wrapper(tmp_path, kind, "inspect", home=home, workspace=home / ".config" / "nested")
    assert result.returncode == 2
    assert "protected" in result.stderr.lower()


def test_wrapper_rejects_invalid_task_bytes(tmp_path):
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_cli(bin_dir, "opencode")
    env = {**os.environ, "HOME": str(home), "PATH": f"{bin_dir}:/usr/bin"}
    env.update({"HOME_SECRET": str(home / ".secret"), "HOST_RUNTIME_MARKER": os.environ["XDG_RUNTIME_DIR"],
                "SOCKET_PATH": str(tmp_path / "missing.sock"), "ROOT_MARKER": str(tmp_path / "root-marker"),
                "WORKSPACE_MARKER": str(workspace / "workspace-marker")})
    result = subprocess.run([sys.executable, str(WRAPPERS["opencode"])], input=b"bad\xfftask",
                            capture_output=True, cwd=workspace, env=env, check=False)
    assert result.returncode == 2
    assert "utf-8" in result.stderr.decode().lower()


def test_wrapper_rejects_nul_task_bytes(tmp_path):
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_cli(bin_dir, "opencode")
    env = {**os.environ, "HOME": str(home), "PATH": f"{bin_dir}:/usr/bin"}
    result = subprocess.run([sys.executable, str(WRAPPERS["opencode"])], input=b"bad\x00task",
                            capture_output=True, cwd=workspace, env=env, check=False)
    assert result.returncode == 2
    assert "nul" in result.stderr.decode().lower()


def test_wrapper_rejects_symlinked_home(tmp_path):
    real_home = tmp_path / "real-home"
    real_home.mkdir()
    home_link = tmp_path / "home"
    home_link.symlink_to(real_home, target_is_directory=True)
    result = run_wrapper(tmp_path, "opencode", "inspect", home=home_link)
    assert result.returncode == 2
    assert "symlink" in result.stderr.lower()


@pytest.mark.parametrize("kind", ["opencode", "agy"])
def test_job_gets_no_host_environment_or_shared_memory(tmp_path, kind):
    result = run_wrapper(tmp_path, kind, "inspect")
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    allowed = {"HOME", "PATH", "PWD", "TMPDIR", "CODEX_HOME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ", "USER"}
    if kind == "agy":
        allowed |= {"XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"}
    assert set(output["env"]) <= allowed
    assert output["ipc"] != os.readlink("/proc/self/ns/ipc")
    assert output["core"] == [1, 1]


@pytest.mark.parametrize("target", ["/home/spqr-worker/.gemini/trustedFolders.json", "bin/planted"])
def test_job_cannot_change_cli_folder_or_agy_state(tmp_path, target):
    state = tmp_path / "home/.gemini/trustedFolders.json"
    state.parent.mkdir(parents=True)
    state.write_text("{}")
    result = run_wrapper(tmp_path, "agy", "inspect", outside=tmp_path / target)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["outside"] == "blocked"


@pytest.mark.parametrize("kind", ["opencode", "agy"])
def test_job_cannot_reach_this_computer_over_the_network(tmp_path, kind):
    listed = json.loads(subprocess.run(["ip", "-j", "-4", "addr"], capture_output=True, check=True).stdout)
    hosts = tuple(address["local"] for link in listed for address in link["addr_info"])
    with socket.create_server(("0.0.0.0", 0)) as server:
        port = server.getsockname()[1]
        for host in hosts:
            socket.create_connection((host, port), 1).close()
        hosts += ("192.0.2.1",)
        result = run_wrapper(tmp_path, kind, "inspect", hosts=hosts, port=port)
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert "127.0.0.1" in hosts
    assert output["network"] == dict.fromkeys(hosts, "blocked")
    assert output["resolver"] == "nameserver 169.254.1.1\n"
    assert output["uid"] == os.getuid()


def test_killing_the_wrapper_kills_the_whole_job(tmp_path):
    seconds = f"9{os.getpid()}"

    def running() -> bool:
        return subprocess.run(["pgrep", "-xf", f"/usr/bin/sleep {seconds}"], capture_output=True).returncode == 0

    def wait_until(expected: bool) -> None:
        deadline = time.monotonic() + 10
        while running() is not expected and time.monotonic() < deadline:
            time.sleep(0.05)
        assert running() is expected

    wrapper = run_wrapper(tmp_path, "opencode", "inspect", sleep=seconds)
    try:
        wait_until(True)
        wrapper.kill()
        wrapper.wait(timeout=5)
        wait_until(False)
    finally:
        subprocess.run(["pkill", "-KILL", "-xf", f"/usr/bin/sleep {seconds}"])


@pytest.mark.parametrize("items", [(), ("/org/freedesktop/secrets/collection/a/1",
                                        "/org/freedesktop/secrets/collection/b/2")])
def test_agy_refuses_unless_exactly_one_login_matches(tmp_path, items):
    result = run_wrapper(tmp_path, "agy", "inspect", login_items=items)
    assert result.returncode == 127
    assert f"expected one agy login in the keyring, found {len(items)}" in result.stderr


def test_agy_proxy_reaches_only_its_own_keyring_item():
    sys.path.insert(0, str(ROOT / "scripts"))
    from worker_sandbox import _proxy_argv

    root = "/org/freedesktop/secrets"
    item = f"{root}/collection/login/7"
    argv = _proxy_argv(7, "unix:path=/run/user/1000/bus", "/tmp/proxy/bus", item)
    allowed = {
        f"DBus.Properties.Get@{root}", f"Secret.Service.OpenSession@{root}",
        f"Secret.Service.Unlock@{root}", f"Secret.Collection.SearchItems@{root}/aliases/default",
        f"Secret.Item.GetSecret@{item}",
    }
    assert argv[4:6] == ["--filter", "--see=org.freedesktop.secrets"]
    assert set(argv[6:]) == {f"--call=org.freedesktop.secrets=org.freedesktop.{rule}" for rule in allowed}


@pytest.mark.parametrize("kind", ["opencode", "agy"])
def test_job_sees_no_login_from_the_host_home(tmp_path, kind):
    home = tmp_path / "home"
    for relative in (".config/opencode/service.json", ".config/opencode/opencode.json",
                     ".local/share/opencode/auth.json", ".local/state/opencode/service.json",
                     ".gemini/oauth_creds.json", ".gemini/google_accounts.json", ".gemini/config/mcp.json",
                     ".gemini/settings.json"):
        path = home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fake-secret")
    result = run_wrapper(tmp_path, kind, "inspect", home=home)
    assert result.returncode == 0, result.stderr
    assert "fake-secret" not in json.loads(result.stdout)["home_text"]


@pytest.mark.parametrize("kind", ["opencode", "agy"])
def test_wrapper_blocks_pathname_unix_socket(tmp_path, kind):
    with tempfile.TemporaryDirectory(dir=ROOT) as location:
        base = Path(location)
        workspace = base / "workspace"
        workspace.mkdir()
        with socket.socket(socket.AF_UNIX) as listener:
            socket_path = workspace / "listener.sock"
            listener.bind(str(socket_path))
            listener.listen()
            result = run_wrapper(base, kind, "inspect", workspace=workspace, socket_path=socket_path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["socket"] == "blocked"


def test_wrapper_fails_clearly_without_bwrap(tmp_path):
    result = run_wrapper(tmp_path, "opencode", "inspect", missing_bwrap=True)
    assert result.returncode != 0
    assert "bwrap" in result.stderr.lower()


def test_wrapper_shebang_imports_without_pydantic(tmp_path):
    result = subprocess.run(
        [str(WRAPPERS["opencode"])], input="", text=True, capture_output=True,
        cwd=tmp_path, env={"HOME": str(tmp_path / "home"), "PATH": "/usr/local/bin:/usr/bin"},
        check=False,
    )
    assert result.returncode == 2
    assert "pydantic" not in result.stderr.lower()


def test_wrapper_refuses_workspace_equal_to_home(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    from worker_sandbox import _validate_workspace

    with pytest.raises(ValueError, match="protected home"):
        _validate_workspace(tmp_path, tmp_path)


def test_wrapper_refuses_cli_directly_in_home(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    from worker_sandbox import _sandbox_argv

    home = tmp_path / "home"
    home.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = home / "opencode"
    cli.write_text("#!/bin/sh\n")
    with pytest.raises(ValueError, match="directly in home"):
        _sandbox_argv("opencode", cli, workspace, (), "task", None, home)


def test_wrapper_uses_open_cwd_and_creates_separate_workspace_parents(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    from worker_sandbox import PRIVATE_HOME, _sandbox_argv

    cli_root = tmp_path / "cli-tree" / "bin"
    home = tmp_path / "home-tree"
    workspace = tmp_path / "workspace-tree" / "project"
    cli_root.mkdir(parents=True)
    home.mkdir()
    workspace.mkdir(parents=True)
    cli = cli_root / "opencode"
    cli.write_text("#!/bin/sh\n")
    state = ((home / ".config/opencode", False),)
    argv = _sandbox_argv("opencode", cli, workspace, state, "task", None, home)

    workspace_bind = next(index for index, value in enumerate(argv)
                          if value == str(workspace) and argv[index - 2:index] == ["--ro-bind", "."])
    assert workspace_bind > argv.index("--dir")
    assert argv.index("--dir") < workspace_bind
    assert ["--chmod", "/usr"] not in [argv[index:index + 2] for index in range(len(argv) - 1)]
    assert str(PRIVATE_HOME) in argv


def test_system_cli_does_not_chmod_system_mount_ancestors():
    sys.path.insert(0, str(ROOT / "scripts"))
    from worker_sandbox import _cli_mounts

    argv = []
    _cli_mounts(argv, Path("/usr/bin/true"))
    assert "--chmod" not in argv


def test_sandbox_keeps_required_lifecycle_and_seccomp_guards(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    from worker_sandbox import _BOOTSTRAP, _sandbox_argv

    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    cli = tmp_path / "bin" / "opencode"
    home.mkdir()
    workspace.mkdir()
    cli.parent.mkdir()
    cli.write_text("#!/bin/sh\n")
    argv = _sandbox_argv("opencode", cli, workspace, (), "task", "/tmp/proxy.sock", home)
    assert "--unshare-pid" in argv
    assert "--die-with-parent" in argv
    assert "systemd" not in " ".join(argv)
    assert "deny_keyring_syscalls()" in _BOOTSTRAP
    assert "libseccomp.so.2" in _BOOTSTRAP


def test_agy_refuses_to_start_without_proxy(monkeypatch):
    sys.path.insert(0, str(ROOT / "scripts"))
    import worker_sandbox

    monkeypatch.setattr(worker_sandbox, "_read_task", lambda: ("task", None))
    monkeypatch.setattr(worker_sandbox.shutil, "which",
                        lambda name: "/usr/bin/bwrap" if name == "bwrap" else "/usr/bin/agy")
    monkeypatch.setattr(worker_sandbox, "_proxy", lambda: None)
    called = False

    def fail_run(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("sandbox must not start without its proxy")

    monkeypatch.setattr(worker_sandbox.subprocess, "run", fail_run)
    assert worker_sandbox.run("agy") == 127
    assert not called


@pytest.mark.parametrize("kind", ["opencode", "agy"])
@pytest.mark.parametrize("location", ["tmp", "repo"])
def test_wrapper_handles_separate_cli_home_workspace_trees(tmp_path, kind, location):
    if location == "tmp":
        root = tmp_path / "trees"
        root.mkdir()
        result = run_wrapper(root, kind, "inspect", home=root / "home-tree",
                             workspace=root / "workspace-tree" / "project",
                             cli_dir=root / "cli-tree")
    else:
        with tempfile.TemporaryDirectory(dir=ROOT) as location_dir:
            root = Path(location_dir)
            result = run_wrapper(root, kind, "inspect", home=root / "home-tree",
                                 workspace=root / "workspace-tree" / "project",
                                 cli_dir=root / "cli-tree")
    assert result.returncode == 0, result.stderr


def test_worker_docs_describe_the_actual_boundary():
    clients = (ROOT / "docs/CLIENTS.md").read_text()
    security = (ROOT / "docs/SECURITY.md").read_text()
    example = (ROOT / "config/bridge.example.toml").read_text()
    assert "not services on this computer" in clients
    assert "pasta" in security and "loopback, private, link-local or Tailscale" in security
    assert "not this computer's services" in example
    assert 'agy mcp add --env "SPQR_CONFIG_DIR=${SPQR_CONFIG_DIR:-$HOME/.config/spqr}" spqr' in clients


def test_example_config_has_all_worker_entries():
    from spqr_bridge.config import load_config

    cfg = load_config(ROOT / "config" / "bridge.example.toml")
    assert {"claude", "codex", "opencode", "hermes", "agy"} <= set(cfg.agents)
    for name in ("claude", "codex", "opencode", "hermes", "agy"):
        assert cfg.agents[name].enabled is False
        assert cfg.agents[name].allow_write is False
