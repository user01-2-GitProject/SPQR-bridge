"""Build an OUTBOX receipt from bridge state, not from an agent's claims."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .store import TERMINAL


@dataclass(frozen=True, slots=True)
class VerifiedTest:
    """An independently observed test exit, supplied only by trusted in-process code.

    The verifier must associate the test with the exact returned work for this task.
    Never construct this from an agent result or any bridge request arguments.
    """

    task_id: str
    check_id: str
    return_code: int

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", self.check_id):
            raise ValueError("check_id must be a short, stable label, not a path or command")
        if type(self.return_code) is not int:
            raise ValueError("return_code must be an observed integer exit code")


def build_dispatch_seal(
    row: Mapping[str, Any], *, verified_test: VerifiedTest | None = None
) -> dict[str, Any] | None:
    """Return a terminal receipt; test evidence never changes the job's outcome."""
    state = row["state"]
    if state not in TERMINAL:
        return None

    task_id = row["task_id"]
    test = verified_test if isinstance(verified_test, VerifiedTest) and verified_test.task_id == task_id else None
    seal = state
    if state == "succeeded":
        seal = "unverified" if test is None else "verified" if test.return_code == 0 else "check_failed"

    return {
        "version": 1,
        "task_id": task_id,
        "agent_id": row["agent_id"],
        "state": state,
        "seal": seal,
        "return_code": row.get("return_code"),
        "returned": {
            "has_result": bool(row.get("result_text")),
            "result_truncated": bool(row.get("result_truncated")),
            "output_truncated": bool(row.get("output_truncated")),
        },
        "test": None if test is None else {
            "check_id": test.check_id,
            "return_code": test.return_code,
        },
    }
