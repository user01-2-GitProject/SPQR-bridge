import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent
WRAPPERS = {
    "opencode": ROOT / "scripts" / "opencode-agent.py",
    "agy": ROOT / "scripts" / "agy-agent.py",
}


def fake_cli(directory: Path, name: str) -> Path:
    path = directory / name
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "task = sys.stdin.read()\n"
        "if os.environ.get('WRITE_OUTSIDE'):\n"
        "    try:\n"
        "        Path = __import__('pathlib').Path\n"
        "        Path(os.environ['WRITE_OUTSIDE']).write_text('no')\n"
        "        outside = 'wrote'\n"
        "    except OSError:\n"
        "        outside = 'blocked'\n"
        "else:\n"
        "    outside = 'not-requested'\n"
        "home = __import__('pathlib').Path.home()\n"
        "state = home / ('.gemini/state-marker' if (home / '.gemini').is_dir() else '.config/opencode/state-marker')\n"
        "try:\n"
        "    state.write_text('ok')\n"
        "    state_result = 'wrote'\n"
        "except OSError:\n"
        "    state_result = 'blocked'\n"
        "print(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd(), 'task': task, 'outside': outside, 'state': state_result}))\n"
    )
    path.chmod(0o700)
    return path


def run_wrapper(tmp_path: Path, kind: str, prompt: str, *, outside: Path | None = None,
                missing_bwrap: bool = False) -> subprocess.CompletedProcess[str]:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    workspace.mkdir()
    bin_dir.mkdir()
    if kind == "opencode":
        for relative in (".config/opencode", ".local/share/opencode", ".cache/opencode"):
            (home / relative).mkdir(parents=True)
    else:
        (home / ".gemini").mkdir()
    fake_cli(bin_dir, kind)
    path_parts = [str(bin_dir)]
    if not missing_bwrap:
        path_parts.append("/usr/bin")
    env = {**os.environ, "HOME": str(home), "PATH": os.pathsep.join(path_parts)}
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
    else:
        assert prompt not in output["argv"]
        assert output["argv"] == [f"--print={prompt}"]


@pytest.mark.parametrize("kind", ["opencode", "agy"])
def test_wrapper_allows_cli_state_but_blocks_host_write(tmp_path, kind):
    outside = tmp_path / "outside.txt"
    result = run_wrapper(tmp_path, kind, "inspect", outside=outside)
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output["outside"] == "blocked"
    assert output["state"] == "wrote"
    assert not outside.exists()


def test_wrapper_fails_clearly_without_bwrap(tmp_path):
    result = run_wrapper(tmp_path, "opencode", "inspect", missing_bwrap=True)
    assert result.returncode != 0
    assert "bwrap" in result.stderr.lower()


def test_example_config_has_all_worker_entries():
    from spqr_bridge.config import load_config

    cfg = load_config(ROOT / "config" / "bridge.example.toml")
    assert {"claude", "codex", "opencode", "hermes", "agy"} <= set(cfg.agents)
    for name in ("claude", "codex", "opencode", "hermes", "agy"):
        assert cfg.agents[name].enabled is False
        assert cfg.agents[name].allow_write is False
