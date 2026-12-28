"""Operator-only: run an independent check and write a JSON dispatch seal to stdout."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from .dispatch_seal import VerifiedTest, build_dispatch_seal
from .envpolicy import current_depth
from .forward import ForwardError, Forwarder
from .launch import read_token_file
from .procs import ProcSpec, run_group


async def verify(forwarder: Forwarder, task_id: str, check_id: str,
                 command: list[str]) -> dict:
    await forwarder.authenticate()
    row = await forwarder.call("get_task", {"task_id": task_id})
    if row.get("task_id") != task_id:
        raise ValueError("bridge returned a different task")
    seal = build_dispatch_seal(row)
    if seal is None:
        raise ValueError("task is not terminal")
    if row["state"] != "succeeded":
        return seal
    workspace = Path.cwd()
    if str(workspace) != row.get("workspace"):
        raise ValueError("run the check from the task's workspace")
    VerifiedTest(task_id, check_id, 0)  # validate before running anything
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "VIRTUAL_ENV")
           if k in os.environ}
    result = await run_group(ProcSpec(argv=command, cwd=str(workspace), env=env, timeout=300))
    if result.outcome != "exited" or result.returncode is None or not result.group_gone:
        raise ValueError(f"check did not complete cleanly ({result.outcome}); no seal updated")
    # Confirm ownership is still valid, including after a long-running check.
    await forwarder.check()
    return build_dispatch_seal(row, verified_test=VerifiedTest(task_id, check_id, result.returncode))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     epilog="End with TASK_ID -- CHECK [ARG ...].")
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--check-id", required=True)
    parser.add_argument("task_id")
    words = sys.argv[1:] if argv is None else argv
    separator = words.index("--") if "--" in words else len(words)
    args = parser.parse_args(words[:separator])
    command = words[separator + 1:]
    if current_depth() > 0:
        parser.error("a bridge worker cannot issue a verification seal")
    if not command:
        parser.error("give an operator-selected check command after --")
    try:
        forwarder = Forwarder(args.socket, read_token_file(args.token_file))
        seal = asyncio.run(verify(forwarder, args.task_id, args.check_id, command))
    except (ForwardError, ValueError) as exc:
        parser.exit(2, f"spqr-verify-dispatch: {exc}\n")
    print(json.dumps(seal, sort_keys=True))
    if seal["seal"] == "check_failed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
