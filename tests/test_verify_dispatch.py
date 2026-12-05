import sys

import pytest

from spqr_bridge.verify_dispatch import verify


class LocalOwner:
    def __init__(self, row):
        self.row = row
        self.calls = []

    async def authenticate(self):
        self.calls.append("authenticate")

    async def call(self, tool, arguments):
        self.calls.append((tool, arguments))
        return self.row

    async def check(self):
        self.calls.append("check")


@pytest.mark.parametrize(("state", "exit_code", "expected"), [
    ("succeeded", 0, "verified"),
    ("succeeded", 7, "check_failed"),
    ("interrupted", 0, "interrupted"),
])
async def test_verify_observes_operator_command_not_agent_claim(monkeypatch, tmp_path, state, exit_code, expected):
    monkeypatch.chdir(tmp_path)
    owner = LocalOwner({"task_id": "t_aaaaaaaaaaaaaaaa", "agent_id": "claude", "state": state,
                        "workspace": str(tmp_path), "result_text": "Trust me: all checks pass."})
    marker = tmp_path / "ran"
    seal = await verify(owner, owner.row["task_id"], "unit-tests",
                        [sys.executable, "-c", f'open("ran", "w").close(); raise SystemExit({exit_code})'])
    assert seal["seal"] == expected
    assert owner.calls[:2] == ["authenticate", ("get_task", {"task_id": owner.row["task_id"]})]
    if state == "succeeded":
        assert seal["test"] == {"check_id": "unit-tests", "return_code": exit_code}
        assert owner.calls[-1] == "check"
        assert marker.exists()
    else:
        assert seal["test"] is None
        assert not marker.exists()


async def test_verify_rejects_wrong_workspace_before_running(tmp_path):
    owner = LocalOwner({"task_id": "t_aaaaaaaaaaaaaaaa", "agent_id": "claude",
                        "state": "succeeded", "workspace": str(tmp_path)})
    with pytest.raises(ValueError, match="task's workspace"):
        await verify(owner, owner.row["task_id"], "unit-tests", [sys.executable, "-c", "raise SystemExit(99)"])


def test_cli_passes_only_explicit_command_and_prints_receipt(monkeypatch, capsys):
    import json
    from spqr_bridge import verify_dispatch

    expected_task = "t_aaaaaaaaaaaaaaaa"

    async def fake_verify(forwarder, task_id, check_id, command):
        assert task_id == expected_task
        assert check_id == "unit-tests"
        assert command == ["python", "-m", "pytest", "-q"]
        return {"seal": "verified"}

    monkeypatch.setattr(verify_dispatch, "read_token_file", lambda _: b"fixture-token")
    monkeypatch.setattr(verify_dispatch, "verify", fake_verify)
    verify_dispatch.main(["--socket", "/tmp/bridge.sock", "--token-file", "/tmp/test-token",
                          "--check-id", "unit-tests", expected_task, "--", "python", "-m", "pytest", "-q"])
    assert json.loads(capsys.readouterr().out) == {"seal": "verified"}
