"""Report the resource that really blocks a job without changing scheduling."""

import asyncio

import pytest

from spqr_bridge.supervisor import Supervisor
from test_supervisor import make_sup  # noqa: F401 - shared async supervisor fixture


@pytest.fixture(autouse=True)
def hold_running_jobs(monkeypatch):
    # Keep workers and leases held deterministically until the test cancels that job.
    async def execute(sup, job, _tmp):
        await job.stop.wait()
        return sup._stopped(job, started=True)

    monkeypatch.setattr(Supervisor, "_execute", execute)


async def wait_for_view(sup, tid, *, state, reason=None):
    async with asyncio.timeout(2):
        while True:
            view = await sup.get(tid)
            if view["state"] == state and view.get("queue_reason") == reason:
                return view
            await asyncio.sleep(0.005)


async def start(sup, ws, access="read_only"):
    job = await sup.start("claude", "queue test", None, str(ws), access)
    return job["task_id"]


async def test_worker_slot_and_reason_disappears_when_unblocked(make_sup):
    sup, ws, _ = make_sup(max_concurrency=1)
    first = await start(sup, ws)
    await wait_for_view(sup, first, state="running")
    second = await start(sup, ws)
    await wait_for_view(sup, second, state="queued", reason="worker_slot")
    assert (await sup.wait(second, 0.01))["queue_reason"] == "worker_slot"

    assert "queue_reason" not in await sup.cancel(first)
    running = await wait_for_view(sup, second, state="running")
    assert "queue_reason" not in running


async def test_lease_reports_writer_waiting_on_reader_and_fifo_followers(make_sup):
    sup, ws, _ = make_sup(max_concurrency=3)
    reader = await start(sup, ws)
    await wait_for_view(sup, reader, state="running")
    writer = await start(sup, ws, "write")
    await wait_for_view(sup, writer, state="queued", reason="active_reader_lease")
    follower = await start(sup, ws)
    await wait_for_view(sup, follower, state="queued", reason="lease_queue")

    await sup.cancel(reader)
    await wait_for_view(sup, writer, state="running")
    await wait_for_view(sup, follower, state="queued", reason="active_writer_lease")
    await sup.cancel(writer)
    assert "queue_reason" not in await wait_for_view(sup, follower, state="running")


async def test_cancel_waiting_writer_releases_lease_queue(make_sup):
    sup, ws, _ = make_sup(max_concurrency=2)
    reader = await start(sup, ws)
    await wait_for_view(sup, reader, state="running")
    writer = await start(sup, ws, "write")
    await wait_for_view(sup, writer, state="queued", reason="active_reader_lease")
    follower = await start(sup, ws)
    await wait_for_view(sup, follower, state="queued", reason="lease_queue")

    cancelled = await sup.cancel(writer)
    assert cancelled["state"] == "cancelled"
    assert "queue_reason" not in cancelled
    await wait_for_view(sup, follower, state="running")
