"""Run lifecycle: create, spawn, cancel, reap.

The once-daily rule is enforced by a partial unique index in the schema, not
here -- an application-level check would race, since two schedulers can both
read "nothing ran today" before either writes.
"""

from __future__ import annotations

import multiprocessing as mp
import os
import signal
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.jobs import locks
from app.models import RunState, Source, SyncProgress, SyncRun

#: A RUNNING row whose worker has not checked in for this long, and whose pid
#: is gone, is presumed dead.
HEARTBEAT_TIMEOUT = timedelta(minutes=2)


class JobRejected(RuntimeError):
    """A run was refused, with a reason worth showing the operator."""


def create_run(
    session: Session, source_key: str, job_type: str, *, manual: bool = False
) -> SyncRun:
    source = session.scalar(select(Source).where(Source.key == source_key))
    if source is None:
        raise JobRejected(f"unknown source {source_key!r}")
    if not source.enabled and not manual:
        raise JobRejected(f"source {source_key!r} is disabled")

    run = SyncRun(
        source_id=source.id,
        job_type=job_type,
        run_date=settings.today(),
        state=RunState.PENDING,
        manual=manual,
    )
    session.add(run)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        # The partial unique index refused a second scheduled run today. This
        # is the requirement working, not an error to paper over.
        raise JobRejected(
            f"{source_key}/{job_type} already ran today "
            f"({settings.today()}); use a manual trigger to override"
        ) from exc
    return run


def spawn(run_id: int) -> mp.Process:
    """Start a worker in its own process.

    'spawn' explicitly: fork is unsafe in a process that already has threads
    (the API server does), and the default differs by platform and Python
    version. The target is a module-level function taking an int, so it
    pickles cleanly under spawn.
    """
    from app.jobs.runner import run_job

    process = mp.get_context("spawn").Process(
        target=run_job, args=(run_id,), daemon=False
    )
    process.start()
    return process


def request_cancel(session: Session, run_id: int) -> bool:
    """Cooperative cancel: the worker notices between items and commits what it
    already has, rather than being killed mid-write."""
    result = session.execute(
        update(SyncRun)
        .where(SyncRun.id == run_id, SyncRun.state.in_([RunState.PENDING, RunState.RUNNING]))
        .values(cancel_requested=True)
    )
    session.commit()
    return result.rowcount == 1


#: A PENDING run whose worker never reached RUNNING is abandoned after this.
#: Without it, a worker that dies during startup leaves the row PENDING for
#: ever -- and, because the partial unique index counts it, burns that
#: source's scheduled slot for the whole day.
PENDING_TIMEOUT = timedelta(minutes=5)

#: Absolute backstop for a RUNNING row, regardless of what pid_alive says.
#: PIDs get recycled, and a recycled pid makes a dead worker look alive for
#: ever; a zombie child also still answers kill(pid, 0).
ABANDONED_AFTER = timedelta(hours=6)

#: Hard ceiling on how long any run may stay RUNNING, measured from
#: `started_at` and applied EVEN WHEN the worker is alive and heartbeating.
#: Every other rule here asks "is the worker dead?"; a worker that is alive,
#: renewing its lease and reporting progress while making none passes all of
#: them and holds its source for ever. The worker's own budget
#: (settings.max_run_seconds / full_max_run_seconds) is cooperative and should
#: fire long before this -- this is for the run that has stopped listening.
#: Must stay above full_max_run_seconds, or it reaps healthy full crawls --
#: `max_run_duration()` raises it when a configured budget would overtake it.
MAX_RUN_DURATION = timedelta(hours=12)


#: How long a worker gets to wind down after the backstop asks it to stop,
#: before it is killed outright. The SIGTERM handler in `run_job` only sets a
#: flag that the job polls between items, so a worker that is truly stuck --
#: the one case this backstop exists for -- never reads it.
TERMINATE_GRACE = timedelta(minutes=5)

#: What a run closed by the backstop is recorded as.
REAPED_REASON = "max runtime exceeded (reaped)"


def max_run_duration() -> timedelta:
    """The backstop actually applied: MAX_RUN_DURATION, or an hour above the
    longest cooperative budget when an operator has raised that past it.
    Otherwise a deliberately long full crawl would be reaped while healthy.
    A budget of 0 is "unlimited" and moves nothing: the backstop is then the
    only bound there is."""
    cooperative = max(settings.max_run_seconds or 0, settings.full_max_run_seconds or 0)
    if cooperative <= 0:
        return MAX_RUN_DURATION
    return max(MAX_RUN_DURATION, timedelta(seconds=cooperative, hours=1))


def _signal(session: Session, run: SyncRun, sig: int) -> bool:
    """Signal the worker of a run that has overrun. True if the signal was sent.

    A pid is only a number, and pids are recycled -- most of all across a
    container restart, where the previous incarnation's worker pids are handed
    straight to new processes, this one included. So the signal goes out only
    when the pid still HOLDS THIS SOURCE'S LEASE: a live worker renews it every
    30 seconds under its own pid, startup clears every lease, and no unrelated
    process can be holding it. And never to ourselves, whatever the row says.

    False therefore means "there is no worker of ours behind this pid": it is
    gone, or the number now belongs to somebody else.
    """
    pid = run.pid
    if not pid or pid <= 1 or pid == os.getpid():
        return False
    if locks.holder(session, run.source_id) != pid:
        return False
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _exited(pid: int) -> bool:
    """Has the worker process actually gone?

    A worker is a child of the process that spawned it, and a killed child
    stays a zombie -- still answering kill(pid, 0) -- until its parent collects
    it. `active_children()` does that collecting as a side effect.
    """
    mp.active_children()
    return not locks.pid_alive(pid)


def _stop_overrunning(
    session: Session, run: SyncRun, now: datetime, limit: timedelta
) -> bool:
    """Drive a run past the backstop towards exit. True once it may be closed.

    The row is closed and the lease released only when no worker of ours is
    left behind the pid. Closing it on SIGTERM alone freed the source while a
    stuck worker carried on, and the next run crawled the same site beside it.

    Asked first, then killed: the first pass sets `cancel_requested` and sends
    SIGTERM; once TERMINATE_GRACE has also passed, SIGKILL. Each step is its
    own reaper pass, so a worker is always asked before it is killed, even when
    the first pass to notice it is already past the grace period.
    """
    if _exited(run.pid):
        return True
    if not run.cancel_requested:
        if not _signal(session, run, 0):
            # Not a worker of ours behind the pid: nothing to ask.
            return True
        run.cancel_requested = True
        # Said now, while the row is still RUNNING: a worker that winds down on
        # its own closes the run itself, and would otherwise record a bare
        # CANCELLED that nobody asked for.
        run.error = REAPED_REASON
        # Committed BEFORE the signal. The worker reads `run.error` from its
        # own connection when it finalises; signalled first, a prompt worker
        # could finish before this transaction landed, see no reason, and
        # close itself as CANCELLED.
        session.commit()
        # False here means it exited in between; the row is closed this pass.
        return not _signal(session, run, signal.SIGTERM)
    if _aware(run.started_at) >= now - limit - TERMINATE_GRACE:
        # Asked, by us or by an operator, and still inside the grace period.
        # Wait -- unless the pid turns out not to be our worker at all.
        return not _signal(session, run, 0)
    if not _signal(session, run, signal.SIGKILL):
        return True
    return _exited(run.pid)


def reap_stale(session: Session) -> list[int]:
    """Fail runs whose worker died without finishing.

    Without this a killed worker leaves a row RUNNING for ever, and its source
    locked with it.
    """
    now = datetime.now(UTC)
    cutoff = now - HEARTBEAT_TIMEOUT
    limit = max_run_duration()
    reaped: list[int] = []

    rows = session.execute(
        select(SyncRun, SyncProgress)
        .outerjoin(SyncProgress, SyncProgress.run_id == SyncRun.id)
        .where(SyncRun.state.in_([RunState.RUNNING, RunState.PENDING]))
    ).all()

    for run, progress in rows:
        beat = progress.heartbeat_at if progress else None
        last = beat or run.started_at
        reason: str | None = None

        if run.state == RunState.PENDING:
            # PENDING rows have no pid to check; age is the only signal.
            created = run.started_at
            if created is None or _aware(created) < now - PENDING_TIMEOUT:
                # Fall back to the run's own date when started_at was never set.
                if run.started_at is not None or run.run_date < now.date():
                    reason = "never started (worker died before claiming the run)"
        elif last is not None and _aware(last) < now - ABANDONED_AFTER:
            # The backstop: too old to be real whatever the pid says.
            reason = "abandoned (no heartbeat for hours)"
        elif run.started_at is not None and _aware(run.started_at) < now - limit:
            # After the abandoned check on purpose: a run that old with no
            # recent heartbeat is a dead worker, and a dead worker's pid is
            # not ours to signal.
            if not _stop_overrunning(session, run, now, limit):
                continue
            reason = REAPED_REASON
        elif locks.pid_alive(run.pid):
            continue
        elif last is None or _aware(last) < cutoff:
            reason = "worker died without finishing (no heartbeat, pid gone)"

        if reason is None:
            continue

        run.state = RunState.FAILED
        run.error = reason
        run.finished_at = now
        if run.pid:
            locks.release(session, run.source_id, run.pid)
        reaped.append(run.id)

    session.commit()
    return reaped


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)
