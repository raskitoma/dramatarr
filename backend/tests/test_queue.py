"""Job queue semantics.

Strict serialization is the one property the whole design rests on: the worker exists as a
single in-process task precisely so that "one job at a time" is enforced by the runtime.
"""

from __future__ import annotations

import asyncio

import pytest

from app.models import JobStatus, JobType

pytestmark = pytest.mark.anyio


async def test_enqueue_creates_queued_job(db, admin_user) -> None:
    from app.workers.queue import enqueue

    job = await enqueue(db, JobType.LIBRARY_SCAN, {"full": False}, created_by_id=admin_user.id)
    await db.commit()

    assert job.status == JobStatus.QUEUED
    assert job.type == JobType.LIBRARY_SCAN
    assert job.progress_percent == 0.0
    assert job.attempts == 0


async def test_jobs_claimed_in_priority_then_creation_order(db, admin_user) -> None:
    from app.workers.queue import claim_next_job, enqueue

    first = await enqueue(db, JobType.LIBRARY_SCAN, {}, priority=100)
    urgent = await enqueue(db, JobType.METADATA_REFRESH, {}, priority=10)
    await enqueue(db, JobType.IMAGE_CACHE, {}, priority=100)
    await db.commit()

    claimed = await claim_next_job(db)
    assert claimed is not None
    assert claimed.id == urgent.id, "lower priority number must run first"

    claimed.status = JobStatus.SUCCEEDED
    await db.commit()

    second = await claim_next_job(db)
    assert second is not None
    assert second.id == first.id, "same priority falls back to creation order"


async def test_only_one_job_runs_at_a_time(db, admin_user) -> None:
    """The property the whole design rests on: a claimed job is never handed out twice."""
    from app.workers.queue import claim_next_job, enqueue

    await enqueue(db, JobType.LIBRARY_SCAN, {})
    await db.commit()

    first = await claim_next_job(db)
    second = await claim_next_job(db)

    assert first is not None
    assert second is None, "a job already RUNNING must not be claimable again"


async def test_running_job_is_not_reclaimed(db) -> None:
    from app.workers.queue import claim_next_job, enqueue

    job = await enqueue(db, JobType.LIBRARY_SCAN, {})
    await db.commit()

    claimed = await claim_next_job(db)
    assert claimed is not None and claimed.status == JobStatus.RUNNING
    assert claimed.id == job.id
    assert await claim_next_job(db) is None


async def test_cancel_requested_is_visible_to_context(db) -> None:
    """Cancellation is cooperative — a long scan polls this between files.

    The flag lives on the running context rather than being re-read from the row, which is
    what makes a cancel take effect without the handler touching the database.
    """
    from app.workers.queue import JobContext, enqueue

    job = await enqueue(db, JobType.LIBRARY_SCAN, {})
    await db.commit()

    ctx = JobContext(job=job, session=db)
    assert ctx.cancelled() is False

    ctx.mark_cancelled()
    assert ctx.cancelled() is True
    assert ctx.cancel_requested is True


async def test_progress_updates_job(db) -> None:
    from app.workers.queue import JobContext, enqueue

    job = await enqueue(db, JobType.LIBRARY_SCAN, {})
    await db.commit()

    ctx = JobContext(job=job, session=db)
    await ctx.progress(42.5, "Scanning Ruta de Cristal")
    # progress() throttles DB writes, so give the in-memory object the assertion.
    assert job.progress_percent == pytest.approx(42.5)
    assert "Ruta de Cristal" in job.progress_message


async def test_events_are_published_to_subscribers() -> None:
    from app.workers.events import publish, subscribe

    received: list[tuple[str, dict]] = []

    async def consume() -> None:
        async for event, data in subscribe():
            received.append((event, data))
            break

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.05)  # let the subscriber register before publishing
    await publish("job.started", {"id": "abc"})
    await asyncio.wait_for(task, timeout=2.0)

    assert received == [("job.started", {"id": "abc"})]


async def test_concurrent_claim_never_double_claims(db) -> None:
    """Concurrent claimants across separate sessions must never claim the same row twice."""
    from app.db import get_sessionmaker
    from app.workers.queue import claim_next_job, enqueue

    j1 = await enqueue(db, JobType.LIBRARY_SCAN, {"n": 1})
    j2 = await enqueue(db, JobType.LIBRARY_SCAN, {"n": 2})
    j3 = await enqueue(db, JobType.LIBRARY_SCAN, {"n": 3})
    await db.commit()

    sessionmaker = get_sessionmaker()

    async def claimant() -> str | None:
        async with sessionmaker() as sess:
            job = await claim_next_job(sess)
            return job.id if job is not None else None

    results = await asyncio.gather(*(claimant() for _ in range(5)))
    claimed_ids = [jid for jid in results if jid is not None]
    assert len(claimed_ids) == 3
    assert set(claimed_ids) == {j1.id, j2.id, j3.id}


async def test_worker_runs_up_to_concurrency_limit_and_preserves_fifo(db, monkeypatch) -> None:
    """Worker executes up to concurrency jobs in parallel, queues the rest in FIFO order."""
    from app.workers import queue as queue_mod

    started: list[str] = []
    running_now = 0
    peak_running = 0
    two_running = asyncio.Event()
    release_first_batch = asyncio.Event()

    async def fake_handler(ctx: queue_mod.JobContext) -> None:
        nonlocal running_now, peak_running
        started.append(ctx.job.id)
        running_now += 1
        peak_running = max(peak_running, running_now)
        if running_now == 2:
            two_running.set()
        if len(started) <= 2:
            await asyncio.wait_for(release_first_batch.wait(), timeout=5.0)
        else:
            await asyncio.sleep(0.02)
        running_now -= 1

    monkeypatch.setattr(queue_mod, "_resolve_handler", lambda _jt: fake_handler)

    j1 = await queue_mod.enqueue(db, JobType.FIND_SOURCE, {"i": 1}, priority=10)
    j2 = await queue_mod.enqueue(db, JobType.FIND_SOURCE, {"i": 2}, priority=10)
    j3 = await queue_mod.enqueue(db, JobType.FIND_SOURCE, {"i": 3}, priority=20)
    j4 = await queue_mod.enqueue(db, JobType.FIND_SOURCE, {"i": 4}, priority=20)
    await db.commit()

    worker = queue_mod.QueueWorker(idle_interval=0.05, concurrency=2)
    monkeypatch.setattr(queue_mod, "_worker", worker)
    worker.start()
    try:
        await asyncio.wait_for(two_running.wait(), timeout=5.0)
        # While 2 are running, j3 and j4 must still be queued and snapshot must show 2 active.
        snap = await queue_mod.queue_snapshot(db)
        assert snap["running"] is True
        assert snap["maxConcurrency"] == 2
        assert len(snap["active"]) == 2
        assert snap["queuedCount"] == 2
        assert started[:2] == [j1.id, j2.id]

        release_first_batch.set()
        deadline = asyncio.get_running_loop().time() + 5.0
        while len(started) < 4 or worker.active_job_ids:
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("jobs did not finish in time")
            await asyncio.sleep(0.02)
    finally:
        await worker.stop(grace=2.0)

    assert peak_running == 2
    assert started == [j1.id, j2.id, j3.id, j4.id]


async def test_cancel_targets_only_specified_running_job(db, monkeypatch) -> None:
    """Cancelling one of two parallel jobs must not cancel the sibling."""
    from app.models import Job
    from app.workers import queue as queue_mod

    both_started = asyncio.Event()
    started_count = 0
    release_all = asyncio.Event()

    async def fake_handler(ctx: queue_mod.JobContext) -> None:
        nonlocal started_count
        started_count += 1
        if started_count == 2:
            both_started.set()
        while not release_all.is_set():
            if ctx.cancelled():
                raise queue_mod.JobCanceled()
            await asyncio.sleep(0.01)

    monkeypatch.setattr(queue_mod, "_resolve_handler", lambda _jt: fake_handler)

    j1 = await queue_mod.enqueue(db, JobType.FIND_SOURCE, {"i": 1})
    j2 = await queue_mod.enqueue(db, JobType.FIND_SOURCE, {"i": 2})
    j1_id, j2_id = j1.id, j2.id
    await db.commit()

    worker = queue_mod.QueueWorker(idle_interval=0.05, concurrency=2)
    monkeypatch.setattr(queue_mod, "_worker", worker)
    worker.start()
    try:
        await asyncio.wait_for(both_started.wait(), timeout=5.0)
        assert worker.request_cancel(j2_id) is True
        # Give j2 a moment to unwind, then release j1.
        await asyncio.sleep(0.05)
        release_all.set()
        deadline = asyncio.get_running_loop().time() + 5.0
        while worker.active_job_ids:
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("worker did not drain")
            await asyncio.sleep(0.02)
    finally:
        await worker.stop(grace=2.0)

    db.expire_all()
    r1 = await db.get(Job, j1_id)
    r2 = await db.get(Job, j2_id)
    assert r1 is not None and r1.status == JobStatus.SUCCEEDED
    assert r2 is not None and r2.status == JobStatus.CANCELED


async def test_library_rename_and_scan_stay_serialized_while_search_runs_in_parallel(
    db, monkeypatch
) -> None:
    """library_scan and library_rename must not overlap, while find_source may run alongside."""
    from app.workers import queue as queue_mod

    scan_started = asyncio.Event()
    search_started = asyncio.Event()
    release_scan = asyncio.Event()
    overlap_rename_with_scan = False
    scan_active = False

    async def fake_handler(ctx: queue_mod.JobContext) -> None:
        nonlocal scan_active, overlap_rename_with_scan
        if ctx.job.type == JobType.LIBRARY_SCAN:
            scan_active = True
            scan_started.set()
            await asyncio.wait_for(release_scan.wait(), timeout=5.0)
            scan_active = False
        elif ctx.job.type == JobType.LIBRARY_RENAME:
            if scan_active:
                overlap_rename_with_scan = True
            await asyncio.sleep(0.01)
        elif ctx.job.type == JobType.FIND_SOURCE:
            search_started.set()
            await asyncio.sleep(0.01)

    monkeypatch.setattr(queue_mod, "_resolve_handler", lambda _jt: fake_handler)

    await queue_mod.enqueue(db, JobType.LIBRARY_SCAN, {}, priority=10)
    await queue_mod.enqueue(db, JobType.LIBRARY_RENAME, {}, priority=20)
    await queue_mod.enqueue(db, JobType.FIND_SOURCE, {}, priority=30)
    await db.commit()

    worker = queue_mod.QueueWorker(idle_interval=0.05, concurrency=2)
    monkeypatch.setattr(queue_mod, "_worker", worker)
    worker.start()
    try:
        await asyncio.wait_for(scan_started.wait(), timeout=5.0)
        # find_source (priority 30) should start in slot 2 while library_rename (priority 20) waits!
        await asyncio.wait_for(search_started.wait(), timeout=5.0)
        release_scan.set()
        deadline = asyncio.get_running_loop().time() + 5.0
        while worker.active_job_ids or (await queue_mod.queue_snapshot(db))["queuedCount"] > 0:
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("jobs did not drain")
            await asyncio.sleep(0.02)
    finally:
        await worker.stop(grace=2.0)

    assert overlap_rename_with_scan is False
