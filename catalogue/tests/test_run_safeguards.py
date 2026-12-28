"""Runs that fail every day, and runs that never end.

Three defects, one theme -- the dashboard could not be trusted:

  * `dedup` re-attempted every pair an operator had REJECTED, was refused by
    `merge_titles`, and logged a failure for it nightly. A permanent decision
    looked like a daily breakage.
  * Flattening a merge chain rewrote `title_merge.survivor_id` straight into
    uq_title_merge_pair, so some merges raised IntegrityError on every attempt.
  * Nothing bounded how long a run could take. A crawl that was alive,
    heartbeating and getting nowhere sat in RUNNING indefinitely, holding its
    source's lock, because every reaping rule asked only "is the worker dead?".
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.dedup import Group, Verdict
from app.jobs import dedup as dedup_job
from app.jobs import locks, runner, scheduler
from app.merge import merge_titles, resolve_survivor, unmerge
from app.models import (
    Base,
    JobType,
    MergeState,
    RunState,
    Source,
    SourceState,
    SyncProgress,
    SyncRun,
    Title,
    TitleAlias,
    TitleMerge,
)
from app.sources.base import Ref, SourceRecord


@pytest.fixture
def session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/safe.db", future=True)
    Base.metadata.create_all(engine)
    # Default expire_on_commit on purpose: a merge rewrites `title` in raw SQL,
    # so an object kept across the commit would show its pre-merge values.
    with Session(engine, future=True) as s:
        yield s


def _titles(session, *names: str) -> list[int]:
    rows = [Title(primary_title=name, normalized_title=name.lower()) for name in names]
    session.add_all(rows)
    session.commit()
    return [row.id for row in rows]


def _merge_rows(session) -> list[tuple[int, int, str]]:
    return sorted(
        (row.loser_id, row.survivor_id, row.state)
        for row in session.scalars(select(TitleMerge))
    )


# =============================================================================
# dedup: an operator's rejection is not a nightly failure
# =============================================================================


def _force_auto(monkeypatch, *ids: int) -> None:
    """Make classification return one AUTO group over exactly these titles.

    The verdict rules are not what is under test, and going through them would
    tie these tests to whatever evidence the rules happen to weigh this month.
    """

    def _groups(candidates):
        members = [c for c in candidates if c.title_id in ids]
        return [Group(key="k", key_kind="title", members=members,
                      verdict=Verdict.AUTO, reason="same show")]

    monkeypatch.setattr(dedup_job, "group_candidates", _groups)


def _reject(session, loser: int, survivor: int) -> None:
    session.add(TitleMerge(loser_id=loser, survivor_id=survivor,
                           state=MergeState.REJECTED, merged_by="operator"))
    session.commit()


def test_a_rejected_pair_is_skipped_not_failed(session, monkeypatch) -> None:
    survivor, loser = _titles(session, "Same Show", "Same Show (Dubbed)")
    _force_auto(monkeypatch, survivor, loser)
    _reject(session, loser, survivor)

    stats = dedup_job.run_dedup(session, dry_run=False)

    assert stats["skipped_rejected"] == 1
    assert stats["failed"] == 0, "a standing decision is not a failure"
    assert stats["merged"] == 0
    assert session.get(Title, loser).merged_into_id is None
    assert _merge_rows(session) == [(loser, survivor, MergeState.REJECTED)]


def test_a_rejected_pair_never_reaches_merge_titles(session, monkeypatch) -> None:
    """The point is not to swallow the refusal but to stop asking: the call
    itself is what logged a warning every night."""
    survivor, loser = _titles(session, "Same Show", "Same Show (Dubbed)")
    _force_auto(monkeypatch, survivor, loser)
    _reject(session, loser, survivor)

    def _must_not_run(*args, **kwargs):
        raise AssertionError("merge_titles was called for a rejected pair")

    monkeypatch.setattr(dedup_job, "merge_titles", _must_not_run)

    stats = dedup_job.run_dedup(session, dry_run=False)
    assert stats["skipped_rejected"] == 1
    assert stats["failed"] == 0


def test_the_same_pair_merges_when_nobody_rejected_it(session, monkeypatch) -> None:
    """The control: without the REJECTED row this exact setup merges, so the
    skip above is caused by the rejection and nothing else."""
    survivor, loser = _titles(session, "Same Show", "Same Show (Dubbed)")
    _force_auto(monkeypatch, survivor, loser)

    stats = dedup_job.run_dedup(session, dry_run=False)

    assert stats["merged"] == 1
    assert stats["skipped_rejected"] == 0
    assert session.get(Title, loser).merged_into_id == survivor


def test_a_rejection_skips_only_its_own_pair_in_a_cluster(session, monkeypatch) -> None:
    survivor, rejected, other = _titles(session, "Same Show", "Same Show B", "Same Show C")
    _force_auto(monkeypatch, survivor, rejected, other)
    _reject(session, rejected, survivor)

    stats = dedup_job.run_dedup(session, dry_run=False)

    assert stats["skipped_rejected"] == 1
    assert stats["merged"] == 1
    assert stats["failed"] == 0
    assert session.get(Title, rejected).merged_into_id is None
    assert session.get(Title, other).merged_into_id == survivor


def test_repeated_runs_keep_skipping_and_never_fail(session, monkeypatch) -> None:
    """The nightly shape: the same verdict, the same rejection, every run."""
    survivor, loser = _titles(session, "Same Show", "Same Show (Dubbed)")
    _force_auto(monkeypatch, survivor, loser)
    _reject(session, loser, survivor)

    for _ in range(3):
        stats = dedup_job.run_dedup(session, dry_run=False)
        assert (stats["skipped_rejected"], stats["failed"]) == (1, 0)

    assert session.scalar(select(func.count(TitleMerge.id))) == 1


def test_only_a_rejected_row_blocks_a_merge(session, monkeypatch) -> None:
    """A PROPOSED row for the pair is a dry run's leftover, not a decision."""
    survivor, loser = _titles(session, "Same Show", "Same Show (Dubbed)")
    _force_auto(monkeypatch, survivor, loser)
    session.add(TitleMerge(loser_id=loser, survivor_id=survivor,
                           state=MergeState.PROPOSED))
    session.commit()

    stats = dedup_job.run_dedup(session, dry_run=False)

    assert stats["merged"] == 1
    assert stats["skipped_rejected"] == 0
    assert _merge_rows(session) == [(loser, survivor, MergeState.APPLIED)]


def test_the_stat_exists_on_a_dry_run(session, monkeypatch) -> None:
    survivor, loser = _titles(session, "Same Show", "Same Show (Dubbed)")
    _force_auto(monkeypatch, survivor, loser)
    _reject(session, loser, survivor)

    stats = dedup_job.run_dedup(session, dry_run=True)

    assert stats["skipped_rejected"] == 0, "a dry run merges nothing, so skips nothing"
    for key in ("titles_scanned", "groups_found", "clusters", "auto", "queued",
                "merged", "absorbed", "failed", "dry_run", "plan"):
        assert key in stats, key


# =============================================================================
# merge: flattening a chain must not collide with uq_title_merge_pair
# =============================================================================


def _row(session, loser: int, survivor: int, state: str, **kw) -> None:
    session.add(TitleMerge(loser_id=loser, survivor_id=survivor, state=state, **kw))
    session.commit()


def test_flattening_does_not_collide_with_a_queued_proposal(session) -> None:
    """C is merged into B, and the nightly job has also PROPOSED C -> A. Merging
    B into A rewrites (C, B) to (C, A) -- the pair that already exists. That
    was an IntegrityError, rolled back and repeated on every attempt."""
    a, b, c = _titles(session, "Alpha", "Bravo", "Charlie")
    merge_titles(session, b, c)
    session.commit()
    _row(session, c, a, MergeState.PROPOSED)

    merge_titles(session, a, b)
    session.commit()

    assert resolve_survivor(session, c) == a
    assert session.get(Title, c).merged_into_id == a, "the chain is flat"
    assert _merge_rows(session) == [
        (b, a, MergeState.APPLIED),
        (c, a, MergeState.APPLIED),
    ]


def test_the_applied_audit_row_is_the_one_that_survives(session) -> None:
    """Of the two colliding rows, the APPLIED one holds the captured links that
    `unmerge` hands back. Dropping it in favour of a stale proposal would make
    the earlier merge impossible to undo."""
    a, b, c = _titles(session, "Alpha", "Bravo", "Charlie")
    merge_titles(session, b, c, reason="the original merge")
    session.commit()
    _row(session, c, a, MergeState.PROPOSED, reason="a stale proposal")

    merge_titles(session, a, b)
    session.commit()

    kept = session.scalars(
        select(TitleMerge).where(TitleMerge.loser_id == c)
    ).one()
    assert kept.state == MergeState.APPLIED
    assert kept.reason == "the original merge"
    assert "links" in json.loads(kept.report_json)

    assert unmerge(session, c)["audit_found"] is True


def test_two_unapplied_rows_collapse_to_one(session) -> None:
    a, b, c = _titles(session, "Alpha", "Bravo", "Charlie")
    _row(session, c, b, MergeState.PROPOSED, reason="against the loser")
    _row(session, c, a, MergeState.PROPOSED, reason="against the survivor")

    merge_titles(session, a, b)
    session.commit()

    assert _merge_rows(session) == [
        (b, a, MergeState.APPLIED),
        (c, a, MergeState.PROPOSED),
    ]
    kept = session.scalars(select(TitleMerge).where(TitleMerge.loser_id == c)).one()
    assert kept.reason == "against the survivor"


def test_a_rejection_against_the_survivor_outlives_a_proposal_against_the_loser(
    session,
) -> None:
    """Negative memory must not be lost to a row that was only ever a proposal."""
    a, b, c = _titles(session, "Alpha", "Bravo", "Charlie")
    _row(session, c, b, MergeState.PROPOSED)
    _row(session, c, a, MergeState.REJECTED, merged_by="operator")

    merge_titles(session, a, b)
    session.commit()

    assert (c, a, MergeState.REJECTED) in _merge_rows(session)
    assert session.scalar(
        select(func.count(TitleMerge.id)).where(TitleMerge.loser_id == c)
    ) == 1


def test_a_rejection_against_the_loser_outlives_a_proposal_against_the_survivor(
    session,
) -> None:
    """The mirror image, and the one that was lost. An operator said X is not
    B; the nightly job has since PROPOSED X -> A. Merging B into A makes B and
    A the same show, so the rejection now speaks about A. Keeping the proposal
    instead put a refused pair back on the review queue."""
    a, b, x = _titles(session, "Alpha", "Bravo", "Xray")
    _row(session, x, b, MergeState.REJECTED, merged_by="operator",
         reason="different shows")
    _row(session, x, a, MergeState.PROPOSED, reason="queued by the nightly job")

    merge_titles(session, a, b)
    session.commit()

    kept = session.scalars(select(TitleMerge).where(TitleMerge.loser_id == x)).one()
    assert (kept.survivor_id, kept.state) == (a, MergeState.REJECTED)
    assert kept.merged_by == "operator"
    assert kept.reason == "different shows"


@pytest.mark.parametrize(
    ("incoming", "existing", "kept"),
    [
        # (X, loser) state, (X, survivor) state, which row's state survives.
        (MergeState.APPLIED, MergeState.REJECTED, "incoming"),
        (MergeState.APPLIED, MergeState.REVERTED, "incoming"),
        (MergeState.REJECTED, MergeState.REVERTED, "incoming"),
        (MergeState.PROPOSED, MergeState.REVERTED, "incoming"),
        (MergeState.REJECTED, MergeState.APPLIED, "existing"),
        (MergeState.PROPOSED, MergeState.REJECTED, "existing"),
        (MergeState.REVERTED, MergeState.PROPOSED, "existing"),
        (MergeState.REJECTED, MergeState.REJECTED, "existing"),
        (MergeState.REVERTED, MergeState.REVERTED, "existing"),
    ],
)
def test_colliding_merge_rows_resolve_by_precedence(
    session, incoming, existing, kept
) -> None:
    """APPLIED > REJECTED > PROPOSED > REVERTED; a tie keeps the existing row."""
    a, b, x = _titles(session, "Alpha", "Bravo", "Xray")
    _row(session, x, b, incoming, reason="incoming")
    _row(session, x, a, existing, reason="existing")

    report = merge_titles(session, a, b)
    session.commit()

    row = session.scalars(select(TitleMerge).where(TitleMerge.loser_id == x)).one()
    assert row.survivor_id == a
    assert row.reason == kept
    assert row.state == (incoming if kept == "incoming" else existing)
    assert report["merge_rows_dropped"] == 1


def test_the_reverse_proposal_does_not_become_a_self_merge(session) -> None:
    """(A, B) -- "fold A into B" -- would be rewritten to (A, A)."""
    a, b = _titles(session, "Alpha", "Bravo")
    _row(session, a, b, MergeState.PROPOSED)

    report = merge_titles(session, a, b)
    session.commit()

    assert _merge_rows(session) == [(b, a, MergeState.APPLIED)]
    assert report["merge_rows_dropped"] == 1
    assert session.scalar(
        select(func.count(TitleMerge.id)).where(
            TitleMerge.loser_id == TitleMerge.survivor_id
        )
    ) == 0


def test_flattening_without_a_collision_still_repoints(session) -> None:
    """The control: the ordinary chain keeps working and nothing is dropped."""
    a, b, c = _titles(session, "Alpha", "Bravo", "Charlie")
    merge_titles(session, b, c)
    session.commit()

    report = merge_titles(session, a, b)
    session.commit()

    assert report["merge_rows_dropped"] == 0
    assert _merge_rows(session) == [
        (b, a, MergeState.APPLIED),
        (c, a, MergeState.APPLIED),
    ]


def test_unrelated_merge_rows_are_left_alone(session) -> None:
    a, b, c, d = _titles(session, "Alpha", "Bravo", "Charlie", "Delta")
    _row(session, d, c, MergeState.PROPOSED)
    _row(session, c, a, MergeState.PROPOSED)

    merge_titles(session, a, b)
    session.commit()

    assert (d, c, MergeState.PROPOSED) in _merge_rows(session)
    assert (c, a, MergeState.PROPOSED) in _merge_rows(session)


def test_a_survivor_with_no_source_still_keeps_the_losing_spelling(session) -> None:
    """A survivor holding no `title_source` gives the alias no source to carry.
    `title_alias.source_id` is nullable, so that is recorded as NULL, not a
    crash."""
    a, b = _titles(session, "Alpha Story", "Alpha Story: Director's Cut")

    report = merge_titles(session, a, b)
    session.commit()

    assert report["alias_added"] is True
    alias = session.scalars(select(TitleAlias).where(TitleAlias.title_id == a)).one()
    assert alias.alias == "Alpha Story: Director's Cut"
    assert alias.source_id is None


def test_a_null_source_alias_is_not_stacked_by_a_second_merge(session) -> None:
    """NULLs are distinct in uq_title_alias, so the constraint alone would let
    the same NULL-source spelling be inserted again by every later merge."""
    a, b, c = _titles(session, "Alpha Story", "Alpha Story: Director's Cut",
                      "Alpha Story: Director's Cut")

    merge_titles(session, a, b)
    session.commit()
    report = merge_titles(session, a, c)
    session.commit()

    assert report["alias_added"] is False
    assert session.scalar(
        select(func.count(TitleAlias.id)).where(TitleAlias.title_id == a)
    ) == 1


# =============================================================================
# runner: a run that outlives its budget stops, and says so
# =============================================================================


def test_incremental_runs_use_their_own_cap(monkeypatch) -> None:
    monkeypatch.setattr(runner.settings, "max_items", 50)
    monkeypatch.setattr(runner.settings, "incremental_max_items", 250)

    assert runner._max_items_for(JobType.INCREMENTAL) == 250
    assert runner._max_items_for(JobType.FULL_CATALOG) == 50
    assert runner._max_items_for(JobType.REPARSE) == 50


def test_a_zero_incremental_cap_means_uncapped(monkeypatch) -> None:
    monkeypatch.setattr(runner.settings, "max_items", 50)
    monkeypatch.setattr(runner.settings, "incremental_max_items", 0)

    assert runner._max_items_for(JobType.INCREMENTAL) == 0, \
        "0 is uncapped; it must not fall back to the full-crawl cap"


def test_the_runtime_budget_depends_on_the_job(monkeypatch) -> None:
    monkeypatch.setattr(runner.settings, "max_run_seconds", 3600)
    monkeypatch.setattr(runner.settings, "full_max_run_seconds", 21600)

    assert runner._max_runtime_for(JobType.FULL_CATALOG) == 21600
    assert runner._max_runtime_for(JobType.INCREMENTAL) == 3600
    assert runner._max_runtime_for(JobType.ACTOR_ROSTER) == 3600


def test_a_zero_budget_is_unlimited(monkeypatch) -> None:
    monkeypatch.setattr(runner.settings, "max_run_seconds", 0)
    monkeypatch.setattr(runner.settings, "full_max_run_seconds", 0)

    assert runner._max_runtime_for(JobType.INCREMENTAL) is None
    assert runner._max_runtime_for(JobType.FULL_CATALOG) is None


def test_the_shipped_defaults_are_the_documented_ones() -> None:
    from app.config import Settings

    fields = Settings.model_fields
    assert fields["incremental_fresh_days"].default == 7
    assert fields["incremental_max_items"].default == 250
    assert fields["max_run_seconds"].default == 3600
    assert fields["full_max_run_seconds"].default == 21600
    assert fields["full_max_run_seconds"].default < scheduler.MAX_RUN_DURATION.total_seconds(), \
        "the reaper's backstop must sit above the longest cooperative budget"


class _Crawl:
    """A source that lists `total` titles and can run out of time part-way."""

    KEY, STUDIO_NAME = "netshort", "NetShort"
    BASE_URL = "https://netshort.com"
    WATCH_URL_TEMPLATE = "https://netshort.com/full-episodes/{external_id}"

    NAMES = ("Amber", "Basalt", "Cobalt", "Dune", "Ember", "Flint", "Garnet", "Heath")

    def __init__(self, total: int, *, overrun_before: int | None = None,
                 overrun_at_end: bool = False, before: dict | None = None) -> None:
        self.total = total
        self.overrun_before = overrun_before
        self.overrun_at_end = overrun_at_end
        self.before = before or {}
        self.ctx = None

    def preflight(self, ctx) -> None:
        self.ctx = ctx

    def discover(self, ctx, mode):
        for n in range(self.total):
            if n in self.before:
                self.before[n]()
            if n == self.overrun_before:
                ctx.started_monotonic -= 10_000_000  # the budget is now spent
            yield Ref(external_id=f"t{n}")
        if self.overrun_at_end:
            ctx.started_monotonic -= 10_000_000
        ctx.set_watermark("t-newest")

    def fetch_detail(self, ctx, ref):
        return ref.external_id

    def parse_detail(self, doc):
        n = int(doc[1:])
        return SourceRecord(external_id=doc, title=f"{self.NAMES[n]} Chronicle {doc}")


@pytest.fixture
def worker(tmp_path, monkeypatch):
    """Everything `run_job` needs, pointed at a throwaway database.

    WAL, because one test writes from a second connection while the worker's
    own session is mid-run -- which is exactly what the scheduler does.
    """
    engine = create_engine(f"sqlite:///{tmp_path}/run.db", future=True,
                           connect_args={"timeout": 30})

    @event.listens_for(engine, "connect")
    def _wal(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    Base.metadata.create_all(engine)
    Sess = sessionmaker(engine, expire_on_commit=False, future=True)

    @contextlib.contextmanager
    def _scope():
        s = Sess()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    with Sess() as s:
        s.add(Source(id=1, key="netshort", base_url="https://netshort.com"))
        s.commit()

    monkeypatch.setattr(runner, "session_scope", _scope)
    monkeypatch.setattr(runner.settings, "data_dir", tmp_path)
    monkeypatch.setattr(runner.settings, "max_items", 0)
    monkeypatch.setattr(runner.settings, "incremental_max_items", 0)
    monkeypatch.setattr(runner.settings, "max_run_seconds", 3600)
    monkeypatch.setattr(runner.settings, "full_max_run_seconds", 21600)

    # run_job installs its own SIGTERM handler in THIS process.
    previous = signal.getsignal(signal.SIGTERM)
    try:
        yield Sess
    finally:
        signal.signal(signal.SIGTERM, previous)
        engine.dispose()


def _start(Sess, monkeypatch, module, job_type=JobType.INCREMENTAL) -> int:
    monkeypatch.setattr(runner, "_load", lambda key: module)
    with Sess() as s:
        run = scheduler.create_run(s, "netshort", job_type, manual=True)
        return run.id


def _outcome(Sess, run_id: int) -> tuple[SyncRun, dict, SourceState | None]:
    with Sess() as s:
        run = s.get(SyncRun, run_id)
        state = s.query(SourceState).filter_by(source_id=1).one_or_none()
        return run, json.loads(run.stats_json), state


def test_a_run_inside_its_budget_succeeds(worker, monkeypatch) -> None:
    """The control for everything below: the same harness, no overrun."""
    run_id = _start(worker, monkeypatch, _Crawl(3))

    assert runner.run_job(run_id) == 0

    run, stats, state = _outcome(worker, run_id)
    assert run.state == RunState.SUCCEEDED
    assert run.error is None
    assert stats["created"] == 3
    assert "timed_out" not in stats
    assert state.watermark == "t-newest"
    assert state.lock_pid is None


def test_a_run_that_outlives_its_budget_is_failed_with_a_clear_error(
    worker, monkeypatch
) -> None:
    """FAILED rather than left RUNNING or passed off as SUCCEEDED: nobody asked
    for the stop, and the dashboard has to show it."""
    run_id = _start(worker, monkeypatch, _Crawl(6, overrun_before=2))

    assert runner.run_job(run_id) == 1

    run, stats, state = _outcome(worker, run_id)
    assert run.state == RunState.FAILED
    assert "max runtime exceeded" in run.error
    assert "3600s" in run.error
    assert run.finished_at is not None


def test_a_timed_out_run_keeps_its_partial_stats(worker, monkeypatch) -> None:
    """Partial stats are the only clue to how far a stuck crawl got."""
    run_id = _start(worker, monkeypatch, _Crawl(6, overrun_before=2))
    runner.run_job(run_id)

    run, stats, _ = _outcome(worker, run_id)
    assert stats["created"] == 2, "the two titles ingested before the deadline"
    assert stats["discovered"] == 2
    assert stats["timed_out"] is True
    with worker() as s:
        assert s.scalar(select(func.count(Title.id))) == 2, "and they were committed"


def test_a_timed_out_run_releases_its_lock_and_keeps_the_old_watermark(
    worker, monkeypatch
) -> None:
    """A watermark is a promise that everything before it was processed. A run
    that stopped early made no such promise."""
    run_id = _start(worker, monkeypatch, _Crawl(6, overrun_before=2))
    runner.run_job(run_id)

    _, _, state = _outcome(worker, run_id)
    assert state.lock_pid is None
    assert state.watermark is None
    with worker() as s:
        assert locks.holder(s, 1) is None


def test_a_full_crawl_gets_the_longer_budget(worker, monkeypatch) -> None:
    module = _Crawl(4, overrun_before=1)
    run_id = _start(worker, monkeypatch, module, JobType.FULL_CATALOG)

    assert runner.run_job(run_id) == 1

    run, _, _ = _outcome(worker, run_id)
    assert module.ctx.max_runtime_seconds == 21600
    assert "21600s" in run.error


def test_an_unlimited_budget_never_stops_a_run(worker, monkeypatch) -> None:
    monkeypatch.setattr(runner.settings, "max_run_seconds", 0)
    module = _Crawl(4, overrun_before=1)
    run_id = _start(worker, monkeypatch, module)

    assert runner.run_job(run_id) == 0

    run, stats, _ = _outcome(worker, run_id)
    assert module.ctx.max_runtime_seconds is None
    assert run.state == RunState.SUCCEEDED
    assert stats["created"] == 4


def test_a_run_that_finished_its_work_is_not_failed_after_the_fact(
    worker, monkeypatch
) -> None:
    """The budget ran out only after the last title was handed over. Nothing
    was cut short, so failing the run would report a problem that did not
    happen -- and discard a watermark it had earned."""
    run_id = _start(worker, monkeypatch, _Crawl(3, overrun_at_end=True))

    assert runner.run_job(run_id) == 0

    run, stats, state = _outcome(worker, run_id)
    assert run.state == RunState.SUCCEEDED
    assert stats["created"] == 3
    assert state.watermark == "t-newest"


def test_an_operator_cancel_is_still_recorded_as_cancelled(worker, monkeypatch) -> None:
    """Folding the deadline into the cancel check must not turn a cancel into a
    timeout, or the other way round."""
    holder: dict = {}

    def _cancel() -> None:
        with worker() as s:
            scheduler.request_cancel(s, holder["run_id"])

    run_id = _start(worker, monkeypatch, _Crawl(5, before={2: _cancel}))
    holder["run_id"] = run_id

    assert runner.run_job(run_id) == 1

    run, stats, _ = _outcome(worker, run_id)
    assert run.state == RunState.CANCELLED
    assert run.error is None
    assert "timed_out" not in stats
    assert stats["created"] == 2


def test_the_incremental_cap_reaches_the_job(worker, monkeypatch) -> None:
    """The seam: settings -> runner -> context -> catalogue job."""
    monkeypatch.setattr(runner.settings, "incremental_max_items", 2)
    monkeypatch.setattr(runner.settings, "max_items", 50)
    module = _Crawl(6)
    run_id = _start(worker, monkeypatch, module)

    runner.run_job(run_id)

    _, stats, _ = _outcome(worker, run_id)
    assert module.ctx.max_items == 2
    assert stats["discovered"] == 2


def test_a_worker_does_not_overwrite_a_run_the_scheduler_already_reaped(
    worker, monkeypatch
) -> None:
    """The reaper marks the run FAILED and signals the worker. The worker then
    winds down and writes its final state -- which used to replace
    "max runtime exceeded (reaped)" with whatever it thought had happened, and
    erase the only record of why the run ended."""
    holder: dict = {}

    def _reap() -> None:
        with worker() as s:
            run = s.get(SyncRun, holder["run_id"])
            run.state = RunState.FAILED
            run.error = "max runtime exceeded (reaped)"
            run.finished_at = datetime.now(UTC)
            s.commit()

    run_id = _start(worker, monkeypatch, _Crawl(3, before={2: _reap}))
    holder["run_id"] = run_id

    assert runner.run_job(run_id) == 1

    run, stats, state = _outcome(worker, run_id)
    assert run.state == RunState.FAILED
    assert run.error == "max runtime exceeded (reaped)"
    assert stats["created"] == 3, "its stats are still worth having"
    assert state.watermark is None, "a reaped run does not advance the watermark"


def test_a_worker_asked_to_stop_by_the_backstop_does_not_call_it_a_cancel(
    worker, monkeypatch
) -> None:
    """The backstop now asks first and closes the row only once the worker is
    gone, so a worker that listens closes the run itself. It must record why --
    nobody cancelled anything -- and must not advance the watermark."""
    holder: dict = {}

    def _ask() -> None:
        with worker() as s:
            run = s.get(SyncRun, holder["run_id"])
            run.cancel_requested = True
            run.error = scheduler.REAPED_REASON
            s.commit()

    run_id = _start(worker, monkeypatch, _Crawl(5, before={2: _ask}))
    holder["run_id"] = run_id

    assert runner.run_job(run_id) == 1

    run, stats, state = _outcome(worker, run_id)
    assert run.state == RunState.FAILED
    assert run.error == "max runtime exceeded (reaped)"
    assert run.finished_at is not None
    assert stats["created"] == 2
    assert state.watermark is None
    assert state.lock_pid is None, "the worker hands the lease back itself"


# =============================================================================
# scheduler: the hard backstop for a run that is alive and going nowhere
# =============================================================================

#: Not a real process. `os.kill` is stubbed wherever this is used.
WORKER_PID = 424_242


@pytest.fixture
def sched(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/sched.db", future=True)
    Base.metadata.create_all(engine)
    Sess = sessionmaker(engine, expire_on_commit=False, future=True)
    with Sess() as s:
        s.add(Source(id=1, key="netshort", base_url="https://netshort.com"))
        s.commit()
        yield s


class _Signals(list):
    """The signals sent, as `(pid, signal)` pairs, plus the stand-in process
    they were sent to.

    `alive` is what the liveness probe answers. SIGTERM never changes it: the
    real handler only sets a flag, and a stuck worker never reads the flag.
    SIGKILL ends the process unless `lingers` is set -- a killed child that
    its parent has not collected yet still answers the probe.
    """

    alive = True
    lingers = False


@pytest.fixture
def kills(monkeypatch):
    """Record signals instead of sending them, against one fake process."""
    sent = _Signals()

    def _kill(pid: int, sig: int) -> None:
        if not sent.alive:
            raise ProcessLookupError
        if sig == 0:
            return None  # the liveness probe: "yes, it exists"
        sent.append((pid, sig))
        if sig == signal.SIGKILL and not sent.lingers:
            sent.alive = False

    monkeypatch.setattr(os, "kill", _kill)
    return sent


def _running(session, *, pid: int = WORKER_PID, started: timedelta,
             beat: timedelta = timedelta(seconds=5),
             lock_pid: int | None = None) -> SyncRun:
    now = datetime.now(UTC)
    run = scheduler.create_run(session, "netshort", JobType.INCREMENTAL, manual=True)
    run.state = RunState.RUNNING
    run.pid = pid
    run.started_at = now - started
    session.add(SyncProgress(run_id=run.id, items_done=7, heartbeat_at=now - beat))
    locks.acquire(session, 1, pid=lock_pid or pid)
    session.commit()
    return run


def test_a_live_run_past_the_backstop_is_asked_to_stop_and_keeps_its_lease(
    sched, kills
) -> None:
    """Alive, heartbeat five seconds old, lease held -- every other rule says
    healthy. It has also been running for thirteen hours.

    THE regression: the row used to be closed and the lease released in this
    same pass. SIGTERM only sets a flag in the worker, so a stuck one carried
    on, and the next run took the freed lease and crawled the site beside it."""
    run = _running(sched, started=timedelta(hours=13))

    assert scheduler.reap_stale(sched) == [], "not closed while the worker lives"

    sched.refresh(run)
    assert run.state == RunState.RUNNING
    assert run.cancel_requested is True
    assert run.finished_at is None
    assert run.error == "max runtime exceeded (reaped)", "the reason is on record"
    assert kills == [(WORKER_PID, signal.SIGTERM)]
    assert locks.holder(sched, 1) == WORKER_PID
    assert locks.acquire(sched, 1, pid=WORKER_PID + 7) is False, \
        "no second worker can take the source"


def test_a_worker_still_alive_after_the_grace_period_is_killed(sched, kills) -> None:
    """Asked on one pass, killed on the next -- and only then is the row closed
    and the source freed."""
    run = _running(sched, started=timedelta(hours=13))

    assert scheduler.reap_stale(sched) == []
    assert scheduler.reap_stale(sched) == [run.id]

    sched.refresh(run)
    assert kills == [(WORKER_PID, signal.SIGTERM), (WORKER_PID, signal.SIGKILL)]
    assert run.state == RunState.FAILED
    assert run.error == "max runtime exceeded (reaped)"
    assert run.finished_at is not None
    assert locks.holder(sched, 1) is None, "the source is free to crawl again"


def test_the_lease_is_held_until_a_killed_worker_is_really_gone(sched, kills) -> None:
    """SIGKILL sent is not the same as process gone. Until the pid stops
    answering, the run stays open and the lease stays put."""
    kills.lingers = True
    run = _running(sched, started=timedelta(hours=13))

    scheduler.reap_stale(sched)
    assert scheduler.reap_stale(sched) == []

    sched.refresh(run)
    assert kills[-1] == (WORKER_PID, signal.SIGKILL)
    assert run.state == RunState.RUNNING
    assert locks.holder(sched, 1) == WORKER_PID

    kills.alive = False
    assert scheduler.reap_stale(sched) == [run.id]

    sched.refresh(run)
    assert run.state == RunState.FAILED
    assert run.error == "max runtime exceeded (reaped)"
    assert locks.holder(sched, 1) is None


def test_a_worker_is_not_killed_inside_the_grace_period(sched, kills) -> None:
    """Two minutes past the backstop: asked, and given time to wind down."""
    run = _running(
        sched, started=scheduler.MAX_RUN_DURATION + timedelta(minutes=2)
    )

    assert scheduler.reap_stale(sched) == []
    assert scheduler.reap_stale(sched) == []

    sched.refresh(run)
    assert kills == [(WORKER_PID, signal.SIGTERM)], "asked once, not killed"
    assert run.state == RunState.RUNNING
    assert locks.holder(sched, 1) == WORKER_PID


def test_a_dead_worker_past_the_backstop_is_reaped_at_once(sched, kills) -> None:
    """Nothing to wait for: no signal, no grace, the source is freed now."""
    kills.alive = False
    run = _running(sched, started=timedelta(hours=13))

    assert scheduler.reap_stale(sched) == [run.id]

    sched.refresh(run)
    assert run.state == RunState.FAILED
    assert run.error == "max runtime exceeded (reaped)"
    assert run.cancel_requested is False
    assert kills == []
    assert locks.holder(sched, 1) is None


def test_a_worker_that_exits_after_being_asked_is_closed_on_the_next_pass(
    sched, kills
) -> None:
    run = _running(sched, started=timedelta(hours=13))
    scheduler.reap_stale(sched)

    kills.alive = False
    assert scheduler.reap_stale(sched) == [run.id]

    sched.refresh(run)
    assert kills == [(WORKER_PID, signal.SIGTERM)], "it went quietly; no SIGKILL"
    assert run.state == RunState.FAILED
    assert locks.holder(sched, 1) is None


def test_a_longer_configured_budget_raises_the_backstop(sched, kills, monkeypatch) -> None:
    """An operator who gives full crawls twenty hours must not have them
    reaped at twelve: the backstop sits an hour above the longest budget."""
    monkeypatch.setattr(scheduler.settings, "full_max_run_seconds", 20 * 3600)
    assert scheduler.max_run_duration() == timedelta(hours=21)

    run = _running(sched, started=timedelta(hours=13))
    assert scheduler.reap_stale(sched) == []

    sched.refresh(run)
    assert run.cancel_requested is False
    assert kills == []

    monkeypatch.setattr(scheduler.settings, "full_max_run_seconds", 21600)
    assert scheduler.max_run_duration() == scheduler.MAX_RUN_DURATION


def test_a_live_run_inside_the_backstop_is_left_alone(sched, kills) -> None:
    """The control: the same run, eleven hours in, is not touched."""
    run = _running(sched, started=timedelta(hours=11))

    assert scheduler.reap_stale(sched) == []

    sched.refresh(run)
    assert run.state == RunState.RUNNING
    assert locks.holder(sched, 1) == WORKER_PID
    assert kills == []


def test_the_backstop_is_overridable(sched, kills, monkeypatch) -> None:
    monkeypatch.setattr(scheduler, "MAX_RUN_DURATION", timedelta(minutes=1))
    # No cooperative budget above it, or the backstop is lifted to clear that.
    monkeypatch.setattr(scheduler.settings, "max_run_seconds", 0)
    monkeypatch.setattr(scheduler.settings, "full_max_run_seconds", 0)
    run = _running(sched, started=timedelta(minutes=5))

    assert scheduler.reap_stale(sched) == []
    sched.refresh(run)
    assert run.cancel_requested is True
    assert kills == [(WORKER_PID, signal.SIGTERM)]


def test_the_backstop_sits_above_every_other_limit() -> None:
    assert scheduler.MAX_RUN_DURATION == timedelta(hours=12)
    assert scheduler.MAX_RUN_DURATION > scheduler.ABANDONED_AFTER


@pytest.mark.parametrize("failure", [ProcessLookupError, PermissionError])
def test_a_worker_that_cannot_be_signalled_is_still_reaped(
    sched, monkeypatch, failure
) -> None:
    """The process may be gone, or not ours to signal. Either way the row must
    not stay RUNNING and the source must not stay locked."""

    def _kill(pid: int, sig: int) -> None:
        raise failure()

    monkeypatch.setattr(os, "kill", _kill)
    run = _running(sched, started=timedelta(hours=13))

    assert scheduler.reap_stale(sched) == [run.id]

    sched.refresh(run)
    assert run.state == RunState.FAILED
    assert run.error == "max runtime exceeded (reaped)"
    assert locks.holder(sched, 1) is None


def test_the_reaper_never_signals_itself(sched, kills) -> None:
    """Pids are recycled across a container restart, and the process that
    inherits an old worker's pid can be the scheduler. The run is still closed;
    the signal is not sent."""
    run = _running(sched, pid=os.getpid(), started=timedelta(hours=13))

    assert scheduler.reap_stale(sched) == [run.id]

    sched.refresh(run)
    assert run.state == RunState.FAILED
    assert kills == []


def test_a_pid_that_does_not_hold_the_lease_is_not_signalled(sched, kills) -> None:
    """A live worker renews this source's lease under its own pid. A pid that
    does not hold it is somebody else's process wearing a recycled number."""
    other = WORKER_PID + 1
    run = _running(sched, started=timedelta(hours=13), lock_pid=other)

    assert scheduler.reap_stale(sched) == [run.id]

    sched.refresh(run)
    assert run.state == RunState.FAILED
    assert kills == []
    assert locks.holder(sched, 1) == other, "and the real holder keeps its lease"


def test_an_old_run_with_a_dead_heartbeat_is_abandoned_not_signalled(sched, kills) -> None:
    """Thirteen hours old AND silent for seven is a dead worker, not a stuck
    one. Its pid is not ours to signal, so the older rule keeps precedence."""
    run = _running(sched, started=timedelta(hours=13), beat=timedelta(hours=7))

    assert scheduler.reap_stale(sched) == [run.id]

    sched.refresh(run)
    assert "abandoned" in run.error
    assert kills == []


def test_reaping_twice_does_nothing_the_second_time(sched, kills) -> None:
    run = _running(sched, started=timedelta(hours=13))

    assert scheduler.reap_stale(sched) == []
    assert scheduler.reap_stale(sched) == [run.id]
    assert scheduler.reap_stale(sched) == []
    assert kills == [(WORKER_PID, signal.SIGTERM), (WORKER_PID, signal.SIGKILL)]


def test_the_backstop_reason_is_committed_before_the_worker_is_signalled(
    sched, monkeypatch
) -> None:
    """The worker reads `run.error` from its OWN connection when it finalises.
    Signalled before the reason was committed, a prompt worker could close
    itself first, find no reason on the row, and record a bare CANCELLED for a
    stop nobody asked for.

    Observed here the way the worker would: from a second connection, at the
    moment the signal lands."""
    run = _running(sched, started=timedelta(hours=13))
    run_id = run.id
    seen: list[tuple[bool, str | None]] = []

    def _kill(pid: int, sig: int) -> None:
        if sig != signal.SIGTERM:
            return None
        with Session(sched.get_bind(), future=True) as other:
            row = other.get(SyncRun, run_id)
            seen.append((row.cancel_requested, row.error))

    monkeypatch.setattr(os, "kill", _kill)

    assert scheduler.reap_stale(sched) == []
    assert seen == [(True, "max runtime exceeded (reaped)")]
