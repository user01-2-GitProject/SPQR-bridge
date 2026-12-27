import json
import os
import socket
import subprocess
import sys
import tempfile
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
        "import json, os, socket, sys\n"
        "from pathlib import Path\n"
        "task = sys.stdin.read()\n"
        "def write_marker(path):\n"
        "    if not path:\n"
        "        return 'not-requested'\n"
        "    try:\n"
        "        Path(path).write_text('no')\n"
        "        return 'wrote'\n"
        "    except OSError:\n"
        "        return 'blocked'\n"
        "outside = write_marker(os.environ.get('WRITE_OUTSIDE'))\n"
        "workspace = write_marker(os.environ.get('WORKSPACE_MARKER'))\n"
        "root_writable = os.access('/', os.W_OK)\n"
        "try:\n"
        "    visible_home_secret = Path(os.environ['HOME_SECRET']).read_text()\n"
        "except OSError:\n"
        "    visible_home_secret = 'blocked'\n"
        "try:\n"
        "    run_visible = Path(os.environ['HOST_RUNTIME_MARKER']).exists()\n"
        "except OSError:\n"
        "    run_visible = False\n"
        "try:\n"
        "    with socket.socket(socket.AF_UNIX) as sock:\n"
        "        sock.connect(os.environ['SOCKET_PATH'])\n"
        "    socket_result = 'connected'\n"
        "except OSError:\n"
        "    socket_result = 'blocked'\n"
        "xdg_home = any(name.startswith('XDG_') and name.endswith('_HOME') for name in os.environ)\n"
        "home = __import__('pathlib').Path.home()\n"
        "sibling = Path(__file__).with_name(Path(__file__).name + '.sibling').read_text()\n"
        "state = home / ('.gemini/sessions/state-marker' if (home / '.gemini').is_dir() else '.local/share/opencode/state-marker')\n"
        "config_path = home / ('.gemini/config-marker' if (home / '.gemini').is_dir() else '.config/opencode/config-marker')\n"
        "data_path = home / ('.gemini/sessions/data-marker' if (home / '.gemini').is_dir() else '.local/share/opencode/data-marker')\n"
        "state_result = write_marker(state)\n"
        "config = write_marker(config_path)\n"
        "data = write_marker(data_path)\n"
        "print(json.dumps({'argv': sys.argv[1:], 'argv0': sys.argv[0], 'cwd': os.getcwd(), 'task': task,\n"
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
                home_secret: Path | None = None, cli_dir: Path | None = None) -> subprocess.CompletedProcess[str]:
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
    path_parts = [str(bin_dir)]
    if not missing_bwrap:
        path_parts.append("/usr/bin")
    env = {**os.environ, "HOME": str(home), "PATH": os.pathsep.join(path_parts),
           "HOST_RUNTIME_MARKER": os.environ["XDG_RUNTIME_DIR"],
           "HOME_SECRET": str(home_secret or home / ".secret"),
           "SOCKET_PATH": str(socket_path or tmp_path / "missing.sock"),
           "WORKSPACE_MARKER": str(workspace_marker or workspace / "workspace-marker")}
    if outside is not None:
        env["WRITE_OUTSIDE"] = str(outside)
    return subprocess.run(
        [sys.executable, str(WRAPPERS[kind])], input=prompt, text=True,
        capture_output=True, cwd=workspace, env=env, check=False,
    )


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
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output["outside"] == "blocked"
    assert output["state"] == "wrote"
    assert output["config"] == "blocked"
    assert output["data"] == "wrote"
    assert not outside.exists()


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


def test_proxy_argv_filters_secret_service_calls():
    sys.path.insert(0, str(ROOT / "scripts"))
    from worker_sandbox import _proxy_argv

    argv = _proxy_argv(7, "unix:path=/run/user/1000/bus", "/tmp/proxy/bus")
    assert "--filter" in argv
    assert "--see=org.freedesktop.secrets" in argv
    assert "--call=org.freedesktop.secrets=org.freedesktop.Secret.Service.OpenSession@/org/freedesktop/secrets" in argv
    assert "--call=org.freedesktop.secrets=org.freedesktop.Secret.Collection.SearchItems@/org/freedesktop/secrets/*" in argv
    assert "--call=org.freedesktop.secrets=org.freedesktop.Secret.Item.GetSecret@/org/freedesktop/secrets/collection/*" in argv
    assert any(value.endswith("Properties.Get@/org/freedesktop/secrets/*") for value in argv)
    assert any(value.endswith("Properties.GetAll@/org/freedesktop/secrets/*") for value in argv)
    assert not any("systemd" in value or "/*/*" in value for value in argv)
    assert "--talk=org.freedesktop.secrets" not in argv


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


def test_opencode_cache_is_throwaway_and_agy_sessions_are_private(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    from worker_sandbox import PRIVATE_HOME, _sandbox_argv, _state_bindings

    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    (home / ".config/opencode").mkdir(parents=True)
    (home / ".local/share/opencode").mkdir(parents=True)
    (home / ".cache/opencode").mkdir(parents=True)
    (home / ".gemini").mkdir()
    (home / ".gemini/config").write_text("{}")
    workspace.mkdir()
    cli = tmp_path / "bin" / "opencode"
    cli.parent.mkdir()
    cli.write_text("#!/bin/sh\n")

    opencode_state = _state_bindings("opencode", home)
    assert (home / ".cache/opencode", True) not in opencode_state
    opencode_argv = _sandbox_argv("opencode", cli, workspace, opencode_state, "task", None, home)
    cache_index = opencode_argv.index(str(PRIVATE_HOME / ".cache/opencode"))
    assert opencode_argv[cache_index - 1] == "--dir"

    agy_state = _state_bindings("agy", home)
    assert (home / ".gemini/config", False) in agy_state
    assert (home / ".gemini", False) not in agy_state
    assert (home / ".gemini/sessions", True) not in agy_state
    agy_argv = _sandbox_argv("agy", cli, workspace, agy_state, "task", None, home)
    assert str(PRIVATE_HOME / ".gemini/sessions") in agy_argv
    assert str(PRIVATE_HOME / ".gemini/antigravity-cli") in agy_argv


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
    assert "machine's loopback network" in clients
    assert "machine's loopback network" in security
    assert "machine loopback network" in example
    assert 'agy mcp add spqr --env "SPQR_CONFIG_DIR=${SPQR_CONFIG_DIR}"' in clients


def test_example_config_has_all_worker_entries():
    from spqr_bridge.config import load_config

    cfg = load_config(ROOT / "config" / "bridge.example.toml")
    assert {"claude", "codex", "opencode", "hermes", "agy"} <= set(cfg.agents)
    for name in ("claude", "codex", "opencode", "hermes", "agy"):
        assert cfg.agents[name].enabled is False
        assert cfg.agents[name].allow_write is False
