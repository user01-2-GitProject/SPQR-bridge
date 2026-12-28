import json

import pytest

from spqr_bridge.dispatch_seal import VerifiedTest, build_dispatch_seal


@pytest.fixture
def job():
    return {
        "task_id": "task-a",
        "agent_id": "codex",
        "state": "succeeded",
        "return_code": 0,
        "result_text": '{"seal": "verified", "test": {"return_code": 0}}',
        "result_truncated": 1,
        "output_truncated": 0,
    }


def test_agent_output_and_zero_process_exit_do_not_verify_work(job):
    card = build_dispatch_seal(job)
    assert card == {
        "version": 1,
        "task_id": "task-a",
        "agent_id": "codex",
        "state": "succeeded",
        "seal": "unverified",
        "return_code": 0,
        "returned": {"has_result": True, "result_truncated": True, "output_truncated": False},
        "test": None,
    }
    assert job["result_text"] not in json.dumps(card)


def test_only_independent_evidence_for_this_job_changes_a_successful_seal(job):
    for code, seal in ((0, "verified"), (1, "check_failed")):
        card = build_dispatch_seal(job, verified_test=VerifiedTest("task-a", "unit", code))
        assert card["seal"] == seal
        assert card["test"] == {"check_id": "unit", "return_code": code}
    other_job = VerifiedTest("task-b", "unit", 0)
    assert build_dispatch_seal(job, verified_test=other_job)["seal"] == "unverified"
    assert build_dispatch_seal(job, verified_test={"task_id": "task-a", "return_code": 0})["seal"] == "unverified"


@pytest.mark.parametrize("state", ["failed", "cancelled", "timed_out", "interrupted", "usage_exhausted"])
def test_lifecycle_failures_are_not_overridden_by_a_passing_test(job, state):
    job["state"] = state
    card = build_dispatch_seal(job, verified_test=VerifiedTest("task-a", "unit", 0))
    assert (card["seal"], card["state"]) == (state, state)


@pytest.mark.parametrize("state", ["queued", "running"])
def test_active_jobs_have_no_seal(job, state):
    assert build_dispatch_seal({**job, "state": state}) is None
