"""v2 principal gate: authentication re-check, ownership, per-job scope, usage stops and loop caps.

Sits in front of one Supervisor. Every call re-reads the operator registry (fail closed) and
re-checks the caller's credential is still listed. See DESIGN-V2.md, Amendment A.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .capabilities import CAPABILITIES, LIMITATIONS
from .paths import PathPolicyError, check_pinned
from .registry import AuthContext, Registry, RegistryError, load_registry, principal_valid
from .supervisor import MAX_TREE_JOBS, BridgeError, Replay, Supervisor, _Job

FAILURE_CAP = 3        # Decision 6 band 3–5: Jimmy's standing "stuck after 3 tries, stop"
DEFAULT_ROUNDS = 5     # Decision 6 band 5–10: grants may raise to 10
LINEAGE_WINDOW = 3600  # seconds; no-grant lineage = principal + agent + workspace per hour
FAILURES = ("failed", "timed_out")
_TASK_ID = re.compile(r"^t_[0-9a-f]{16}$")
_AGENT_ID = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def _auth_error() -> BridgeError:
    return BridgeError("unauthenticated", "authentication required")


def _grant_error() -> BridgeError:
    return BridgeError("grant_denied", "no usable grant with that id for this principal")


def _within(ws: Path, roots: list[Path]) -> bool:
    return any(ws == r or ws.is_relative_to(r) for r in roots)


class PrincipalGate:
    def __init__(self, sup: Supervisor, registry_path: str | Path, auth: AuthContext,
                 parent: _Job | None = None):
        self.sup, self.store, self.path, self.auth = sup, sup.store, Path(registry_path), auth
        self.pid = auth.principal_id
        self.parent = parent
        self.protected = self.path.resolve()  # no job workspace may contain the registry
        sup.classify_usage = True

    # ---- authority -------------------------------------------------------
    def _registry(self) -> tuple[Registry, Any]:
        try:
            reg = load_registry(self.path)
        except (RegistryError, OSError, RuntimeError):
            raise _auth_error() from None
        p = principal_valid(reg, self.pid, self.auth.credential_digest, self.auth.transport)
        if p is None:
            raise _auth_error()
        return reg, p

    def _scope(self, reg: Registry, p, grant_id: str | None) -> dict:
        if grant_id is None:  # silence is never a broad grant
            return {"grant_id": None, "access": "read_only", "agents": list(p.agents),
                    "roots": [str(r) for r in p.roots], "max_rounds": DEFAULT_ROUNDS}
        g = reg.grants.get(grant_id) if isinstance(grant_id, str) else None
        now = datetime.now(timezone.utc)
        if g is None or g.principal != self.pid or not (g.issued_at <= now < g.expires_at):
            raise _grant_error()
        agents = [a for a in (g.agents if g.agents is not None else p.agents) if a in p.agents]
        roots = [r for r in (g.roots if g.roots is not None else p.roots) if _within(r, p.roots)]
        access = "write" if g.access == "write" and p.allow_write else "read_only"
        return {"grant_id": grant_id, "access": access, "agents": agents, "roots": [str(r) for r in roots],
                "max_rounds": g.max_rounds}

    def _audit(self, tool: str, outcome: str, task_id=None, agent_id=None, grant_id=None) -> None:
        ok = lambda v, rx: v if isinstance(v, str) and rx.match(v) else None  # noqa: E731
        try:
            self.store.audit(self.pid, tool, outcome, ok(task_id, _TASK_ID),
                             agent_id if agent_id in self.sup.cfg.agents else None, ok(grant_id, _AGENT_ID))
        except Exception as e:  # audit storage failure stops new execution
            self.sup.failed = f"audit write failed ({type(e).__name__}); restart the bridge"

    # ---- tools ---------------------------------------------------------------
    async def start(self, agent_id: str, task: str, context: str | None, workspace: str,
                    access: str = "read_only", timeout_seconds: int | None = None,
                    idempotency_key: str | None = None, grant_id: str | None = None) -> dict:
        try:
            view = await self._start(agent_id, task, context, workspace, access, timeout_seconds,
                                     idempotency_key, grant_id)
        except BridgeError as e:
            self._audit("start_task", e.code, agent_id=agent_id, grant_id=grant_id)
            raise
        self._audit("start_task", "replayed" if view.get("replayed") else "admitted", view["task_id"],
                    agent_id, grant_id)
        return view

    def _allowed(self, scope: dict, agent_id: str, access: str, ws: str | None) -> None:
        if agent_id not in scope["agents"]:
            raise BridgeError("agent_denied", "agent not within this job's scope")
        if access == "write" and scope["access"] != "write":
            raise BridgeError("access_denied", "write access not granted for this job")
        if ws is not None:
            try:
                w = Path(ws).resolve()
            except (OSError, ValueError, RuntimeError):
                raise BridgeError("workspace_denied", "workspace not within this job's scope") from None
            if not _within(w, [Path(r) for r in scope["roots"]]) or _within(self.protected, [w]):
                raise BridgeError("workspace_denied", "workspace not within this job's scope")

    async def _start(self, agent_id, task, context, workspace, access, timeout_seconds, idempotency_key,
                     grant_id) -> dict:
        reg, p = self._registry()
        parent = self.parent
        root = None
        receipt_owner = self.pid
        requested_timeout = timeout_seconds
        if parent is not None:
            parent_row = self.sup._row(parent.tid)
            root = self.sup._row(parent_row["root_task_id"])
            if grant_id is not None and grant_id != parent_row["grant_id"]:
                raise _grant_error()
            grant_id = parent_row["grant_id"]
            receipt_owner = f"job:{parent.tid}"
            remaining = math.floor(parent.deadline - asyncio.get_running_loop().time())
            if remaining < 1 or (timeout_seconds is not None and timeout_seconds > remaining):
                raise BridgeError("timeout_denied", "child timeout must fit within the parent's remaining time")
            if timeout_seconds is None:
                timeout_seconds = min(remaining, self.sup.s.default_timeout_seconds)
        current_scope = self._scope(reg, p, grant_id)
        scope = current_scope
        if parent is not None:
            ceiling = json.loads(parent_row["scope_json"])
            scope = dict(current_scope,
                         agents=[a for a in current_scope["agents"] if a in ceiling["agents"]],
                         roots=[parent_row["workspace"]],
                         max_rounds=min(current_scope["max_rounds"], ceiling["max_rounds"]))
            if not parent.write:
                scope["access"] = "read_only"
        # checked before pinning too, so probing outside scope cannot tell which paths exist
        absolute_workspace = workspace if isinstance(workspace, str) and workspace.startswith("/") else None
        self._allowed(scope, agent_id, access, absolute_workspace)
        if parent is not None:
            self._allowed(current_scope, agent_id, access, absolute_workspace)
        if idempotency_key is not None and not (isinstance(idempotency_key, str) and 1 <= len(idempotency_key) <= 128):
            raise BridgeError("invalid_idempotency_key", "key must be 1..128 chars")
        receipt_key = idempotency_key
        if parent is not None and idempotency_key is not None:
            receipt_key = hashlib.sha256(idempotency_key.encode()).hexdigest()
        cleared = reg.usage_cleared.get(agent_id)
        cleared_ts = cleared.timestamp() if cleared else 0.0

        pinned: dict[str, str] = {}

        def admit(req_hash: str, ws: str) -> dict:
            self._allowed(scope, agent_id, access, ws)
            if parent is not None:
                self._allowed(current_scope, agent_id, access, ws)
                try:
                    check_pinned(parent.ws, self.sup.s.allowed_roots, [self.sup.s.state_dir])
                except PathPolicyError:
                    raise BridgeError("workspace_changed", "parent workspace moved") from None
            pinned["ws"] = ws
            if receipt_key is not None:
                prior = self.store.receipt(receipt_owner, receipt_key)
                if prior:
                    if prior["request_hash"] != req_hash:
                        raise BridgeError("idempotency_conflict", "key already used for a different request")
                    raise Replay(self._replay(prior["task_id"]))
            if self.store.usage_stopped(agent_id, cleared_ts):
                raise BridgeError("usage_stopped", f"{agent_id!r} stopped on usage; waiting for Jimmy to clear it")
            if root is not None:
                if self.store.tree_usage_exhausted(root["task_id"]):
                    raise BridgeError("usage_stopped", "a job in this tree exhausted usage")
                if self.store.tree_size(root["task_id"]) >= MAX_TREE_JOBS:
                    raise BridgeError("tree_cap_reached", "delegation tree job limit reached")
            self._check_loop(scope, root["agent_id"] if root else agent_id, root["workspace"] if root else ws)
            return {"principal_id": self.pid, "grant_id": scope["grant_id"], "receipt_key": receipt_key,
                    "receipt_owner": receipt_owner, "scope_json": json.dumps(scope, sort_keys=True)}

        def prelaunch() -> None:  # same checks as admission, against the registry as it is now
            reg2, p2 = self._registry()
            self._allowed(self._scope(reg2, p2, grant_id), agent_id, access, pinned["ws"])
            if parent is not None:
                try:
                    check_pinned(parent.ws, self.sup.s.allowed_roots, [self.sup.s.state_dir])
                except PathPolicyError:
                    raise BridgeError("workspace_changed", "parent workspace moved") from None
            if self.sup.s.delegation:
                cleared2 = reg2.usage_cleared.get(agent_id)
                if self.store.usage_stopped(agent_id, cleared2.timestamp() if cleared2 else 0.0):
                    raise BridgeError("usage_stopped", "agent stopped on usage")

        try:
            row = await self.sup.start(agent_id, task, context, workspace, access, timeout_seconds,
                                       None, admit=admit, prelaunch=prelaunch, parent=parent, origin=self.auth,
                                       hash_timeout=requested_timeout if parent is not None else timeout_seconds)
        except Replay as r:
            return r.view
        return self._owned_view(row["task_id"])

    def _check_loop(self, scope: dict, agent_id: str, ws: str) -> None:
        """Decision 6 caps over one lineage (one query feeds all three checks)."""
        jobs = self.store.lineage(self.pid, scope["grant_id"], agent_id, ws, time.time() - LINEAGE_WINDOW)
        if len(jobs) >= scope["max_rounds"]:
            raise BridgeError("round_cap_reached", f"{scope['max_rounds']} rounds used; ask Jimmy for a new grant")
        finished = [j for j in jobs if j["state"] not in ("queued", "running")]
        if self.sup.s.delegation:
            finished.sort(key=lambda j: j["finished_at"] or 0, reverse=True)
        streak = 0
        for j in finished:
            if j["state"] != "succeeded" and j["state"] not in FAILURES:
                continue  # cancelled/interrupted are neither progress nor failure
            if j["state"] == "succeeded":
                break
            streak += 1
        if streak >= FAILURE_CAP:
            raise BridgeError("retry_cap_reached", f"{FAILURE_CAP} failures in a row; stopping for Jimmy")
        finished = [j for j in finished if j["state"] == "succeeded" or j["state"] in FAILURES]
        if len(finished) >= 2:
            a, b = finished[0], finished[1]
            if (a["state"], a["result_text"], a["error"]) == (b["state"], b["result_text"], b["error"]):
                raise BridgeError("no_progress", "the last two rounds produced the same result; stopping")

    def _replay(self, task_id: str) -> dict:
        row = self.store.get(task_id)
        if row is None:  # pruned: never re-executed
            return {"task_id": task_id, "state": "result_expired", "terminal": True, "replayed": True,
                    "principal_id": self.pid}
        return dict(self._owned_view(task_id), replayed=True)

    def _owned_row(self, task_id: str) -> dict:
        row = self.store.get(task_id) if isinstance(task_id, str) and _TASK_ID.match(task_id) else None
        if (row is None or row.get("principal_id") != self.pid
                or (self.parent is not None and row.get("parent_task_id") != self.parent.tid)):
            raise BridgeError("unknown_task", "no such task_id")  # foreign and missing look the same
        return row

    def _owned_view(self, task_id: str) -> dict:
        row = self._owned_row(task_id)
        return dict(self.sup._view(row), principal_id=row["principal_id"], grant_id=row["grant_id"])

    async def _audited(self, tool: str, task_id, coro_fn) -> dict:
        try:
            out = await coro_fn()
        except BridgeError as e:
            self._audit(tool, e.code, task_id)
            raise
        self._audit(tool, "ok", task_id)
        return out

    async def list_tasks(self, limit: int) -> dict:
        async def run():
            self._registry()
            return {"tasks": self.store.recent_tasks(self.pid, limit)}
        return await self._audited("list_tasks", None, run)

    async def wait(self, task_id: str, seconds: float) -> dict:
        async def run():
            self._registry()
            self._owned_row(task_id)
            await self.sup.wait(task_id, seconds)
            self._registry()  # revalidate before returning protected output after a wait
            return self._owned_view(task_id)
        return await self._audited("get_task", task_id, run)

    async def cancel(self, task_id: str) -> dict:
        async def run():
            self._registry()
            self._owned_row(task_id)
            await self.sup.cancel(task_id)
            return self._owned_view(task_id)
        return await self._audited("cancel_task", task_id, run)

    def list_agents(self) -> dict:
        reg, p = self._registry()
        allowed = p.agents
        write = p.allow_write
        if self.parent is not None:
            row = self.sup._row(self.parent.tid)
            latest = self._scope(reg, p, row["grant_id"])
            frozen = json.loads(row["scope_json"])
            allowed = [a for a in frozen["agents"] if a in latest["agents"]]
            write = self.parent.write and latest["access"] == "write"
        agents = []
        for aid in allowed:
            a = self.sup.cfg.agents.get(aid)
            if a is None:
                continue
            agents.append({"id": aid, "adapter": a.adapter, "enabled": a.enabled,
                           "access_modes": ["read_only"],  # without a grant
                           "write_possible_with_grant": a.allow_write and write,
                           "description": a.description,
                           "capabilities": CAPABILITIES[a.adapter],
                           "limitations": list(LIMITATIONS[a.adapter])})
        self._audit("list_agents", "ok")
        return {"agents": agents, "max_timeout_seconds": self.sup.s.max_timeout_seconds,
                "note": ("child work inherits this job's grant, workspace and remaining time"
                         if self.parent else "write and wider scope need a grant from Jimmy (pass grant_id)")}
