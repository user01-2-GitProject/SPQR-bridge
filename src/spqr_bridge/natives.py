"""omp native-library preparation.

omp ships its native addon inside the binary and unpacks it to ~/.omp/natives/<version>
the first time a new version runs. Sandboxed omp jobs see ~/.omp read-only, so after every
omp self-update each job died with "Failed to load pi_natives native addon ... EROFS".

Before the first sandboxed omp job of a binary we have not prepared yet (keyed by path, size
and mtime, which a self-update changes), run that binary once outside the sandbox with
`--help` and no task input: omp unpacks its natives and exits. Jobs themselves stay
sandboxed, and ~/.omp stays read-only to them (a writable natives dir would let a job plant
native code that later runs unsandboxed).
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Awaitable, Callable

from .config import AgentConfig

PREPARE_ARGV = ("--help",)
PREPARE_TIMEOUT = 60.0

Key = tuple[str, int, int]
Runner = Callable[[list[str]], Awaitable[bool]]


def natives_key(agent: AgentConfig) -> Key | None:
    """Identity of the omp binary a sandboxed omp agent runs, or None when nothing to prepare."""
    if agent.adapter != "omp" or agent.sandbox is None:
        return None
    try:
        real = Path(os.path.realpath(agent.binary))
        st = real.stat()
    except OSError:
        return None
    return (str(real), st.st_size, st.st_mtime_ns)


class OmpNatives:
    def __init__(self) -> None:
        self._done: set[Key] = set()
        self._lock = asyncio.Lock()

    async def ensure(self, agent: AgentConfig, run: Runner) -> None:
        """Prepare once per binary identity. A failed preparation is retried on the next job;
        it never fails the job by itself (the job reports omp's own error if natives are missing)."""
        key = natives_key(agent)
        if key is None or key in self._done:
            return
        async with self._lock:
            if key in self._done:
                return
            if await run([key[0], *PREPARE_ARGV]):
                self._done.add(key)
