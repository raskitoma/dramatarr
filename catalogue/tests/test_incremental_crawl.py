"""Incremental crawls must stay incremental.

Two adapters ran a full crawl every night under the name "incremental":

  * NetShort walked every `site_play_*` sitemap and yielded every id in them --
    ~15,000 detail fetches at one request a second, so the daily job took about
    two days and never finished before the next one was due.
  * GoodShort's early stop asked whether a page added anything to THIS RUN's
    seen set. The listing is shuffled, so the answer was always yes, the stop
    never fired, and ~5,800 details were re-fetched nightly.

Neither compared a listed id against what the database already held. These
tests pin that comparison (`ctx.known_ids`), the bounds around it, and the job
that fills it in. Everything is offline, through stub fetchers.
"""

from __future__ import annotations

import random
import re
import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, update
from sqlalchemy.orm import Session

from app.fetch.types import RawDoc, Verdict
from app.ingest import ensure_source, ingest_record
from app.jobs import catalog
from app.jobs.catalog import fresh_external_ids, run_catalog_sync
from app.jobs.context import RunContext
from app.models import Base, TitleSource
from app.sources import goodshort, netshort
from app.sources.base import Mode, Ref, SourceRecord


class _Result:
    def __init__(self, doc: RawDoc, ok: bool = True) -> None:
        self.doc, self.ok = doc, ok


class _Ctx:
    """The adapter-facing context, with a cancel that can fire mid-run."""

    def __init__(self, fetcher, *, max_items: int = 0, watermark: str | None = None,
                 known_ids: set[str] | None = None,
                 stale_order: dict[str, int] | None = None,
                 cancel_after_checks: int | None = None) -> None:
        self.fetcher = fetcher
        self.max_items = max_items
        self.watermark = watermark
        # None is kept as None: "nobody looked" and "nothing is fresh" differ.
        self.known_ids = None if known_ids is None else set(known_ids)
        self.stale_order = stale_order
        self.state: dict = {}
        self.marks: list[str] = []
        self._checks = 0
        self._cancel_after = cancel_after_checks

    def set_watermark(self, value: str) -> None:
        self.marks.append(value)

    def progress(self, *args, **kwargs) -> None:
        pass

    def cancelled(self) -> bool:
        self._checks += 1
        return self._cancel_after is not None and self._checks > self._cancel_after


# =============================================================================
# NetShort
# =============================================================================


def _ns(n: int) -> str:
    """A 19-digit title id; a higher `n` is a newer title."""
    return str(1_000_000_000_000_000_000 + n)


def _sitemap(ids: list[str]) -> str:
    return "<urlset>" + "".join(
        f"<url><loc>https://netshort.com/episode/show-{i}-ep-2</loc></url>" for i in ids
    ) + "</urlset>"


class _NsFetcher:
    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages
        self.requested: list[str] = []

    def get(self, url: str, classify=None) -> _Result:
        self.requested.append(url)
        body = self.pages.get(url)
        if body is None:
            return _Result(RawDoc(url=url, status=404, headers={}, body=b""), ok=False)
        ctype = "application/xml" if url.endswith(".xml") else "text/html"
        return _Result(RawDoc(url=url, status=200, headers={"content-type": ctype},
                              body=body.encode()))


def _ns_pages(*sitemaps: list[str]) -> dict[str, str]:
    """A site whose sitemap index lists one `site_play_N.xml` per argument, plus
    a root with a genre page so a FULL run has route (b) to walk."""
    index = "<sitemapindex>" + "".join(
        f"<sitemap><loc>https://netshort.com/site_play_{n}.xml</loc></sitemap>"
        for n in range(1, len(sitemaps) + 1)
    ) + "</sitemapindex>"
    pages = {f"{netshort.BASE_URL}{netshort.SITEMAP_INDEX}": index}
    for n, ids in enumerate(sitemaps, start=1):
        pages[f"https://netshort.com/site_play_{n}.xml"] = _sitemap(ids)
    pages[f"{netshort.BASE_URL}/"] = (
        '<html><a href="/drama/Genre-2000000000000000001">G</a></html>'
    )
    pages["https://netshort.com/drama/Genre-2000000000000000001"] = (
        '<html><head><script id="json-ld" type="application/ld+json">'
        '{"@graph":[{"@type":"CollectionPage"}]}</script></head><body><script>'
        'self.__next_f.push([1,"[{\\"shortPlayId\\":\\"3000000000000000001\\",'
        '\\"shortPlayName\\":\\"Genre Only\\",\\"shortPlayLibraryId\\":\\"9\\"}]"])'
        "</script></body></html>"
    )
    return pages


def _ns_run(pages, mode=Mode.INCREMENTAL, **ctx_kwargs):
    fetcher = _NsFetcher(pages)
    ctx = _Ctx(fetcher, **ctx_kwargs)
    refs = list(netshort.discover(ctx, mode))
    return [r.external_id for r in refs], ctx, fetcher


def test_netshort_incremental_hands_over_only_unknown_titles() -> None:
    """The defect itself: every id in every sitemap was yielded, every night."""
    pages = _ns_pages([_ns(1), _ns(2), _ns(3), _ns(4), _ns(5)])
    ids, ctx, _ = _ns_run(pages, known_ids={_ns(1), _ns(2), _ns(4)})

    assert sorted(ids) == [_ns(3), _ns(5)]
    assert ctx.state["skipped_known"] == 3


def test_netshort_incremental_with_everything_known_fetches_nothing() -> None:
    """The steady state of a healthy daily run: nothing to do, and it says so
    rather than re-fetching the catalogue."""
    everything = [_ns(n) for n in range(1, 8)]
    ids, ctx, _ = _ns_run(_ns_pages(everything), known_ids=set(everything))

    assert ids == []
    assert ctx.state["skipped_known"] == 7


def test_netshort_cap_counts_refs_handed_over_not_ids_skipped() -> None:
    """Counting skipped ids against the cap ends the run before it reaches
    anything new: six known ids ahead of the new ones must not spend a cap of 2."""
    known = [_ns(n) for n in range(1, 7)]
    new = [_ns(n) for n in range(7, 11)]
    ids, _, _ = _ns_run(_ns_pages(known + new), known_ids=set(known), max_items=2)

    assert len(ids) == 2
    assert set(ids) <= set(new)


def test_netshort_cap_bounds_an_incremental_run() -> None:
    everything = [_ns(n) for n in range(1, 21)]
    ids, _, _ = _ns_run(_ns_pages(everything), max_items=5)
    assert len(ids) == 5

    uncapped, _, _ = _ns_run(_ns_pages(everything), max_items=0)
    assert len(uncapped) == 20, "0 means uncapped"


def test_netshort_cap_is_spent_on_the_newest_titles_first() -> None:
    """Sitemap order is not id order. Cutting at the cap in sitemap order spends
    it on whatever the first file lists and never reaches a title published
    yesterday in the last one -- so the cut is made newest-first, across files."""
    first_file = [_ns(n) for n in range(1, 6)]
    last_file = [_ns(40), _ns(6), _ns(41)]
    ids, _, fetcher = _ns_run(_ns_pages(first_file, last_file), max_items=2)

    assert ids == [_ns(41), _ns(40)]
    assert "https://netshort.com/site_play_2.xml" in fetcher.requested


def test_netshort_watermark_tracks_every_id_seen_including_skipped_ones() -> None:
    """If only yielded ids moved the marker, a run that skipped the newest
    titles as already known would walk it backwards."""
    pages = _ns_pages([_ns(2), _ns(9), _ns(5)])
    ids, ctx, _ = _ns_run(pages, known_ids={_ns(9), _ns(5)})

    assert ids == [_ns(2)]
    assert ctx.marks[-1] == _ns(9)


def test_netshort_watermark_survives_the_cap() -> None:
    pages = _ns_pages([_ns(3), _ns(8), _ns(1)])
    _, ctx, _ = _ns_run(pages, max_items=1)
    assert ctx.marks[-1] == _ns(8)


def test_netshort_falls_back_to_the_watermark_without_known_ids() -> None:
    """A caller that could not say what is known still must not get the whole
    catalogue: everything at or below the stored marker is skipped."""
    pages = _ns_pages([_ns(1), _ns(5), _ns(6), _ns(9)])
    ids, ctx, _ = _ns_run(pages, watermark=_ns(5))

    assert sorted(ids) == [_ns(6), _ns(9)]
    assert ctx.state["skipped_known"] == 2


def test_netshort_known_ids_take_precedence_over_the_watermark() -> None:
    """The watermark cannot tell a stale title from a fresh one, so it is only
    the fallback. An older title that is NOT known is still due a fetch."""
    pages = _ns_pages([_ns(1), _ns(5), _ns(9)])
    ids, _, _ = _ns_run(pages, known_ids={_ns(9)}, watermark=_ns(9))

    assert sorted(ids) == [_ns(1), _ns(5)]


def test_netshort_an_empty_known_set_does_not_fall_back_to_the_watermark() -> None:
    """Empty is an answer -- the database was asked and nothing in it is fresh
    (the first run after an outage, or a freshness window of 0). Treating it
    as "unknown" applied the watermark floor and skipped every title at or
    below it: exactly the stale ones, exactly when all of them were due."""
    pages = _ns_pages([_ns(1), _ns(5), _ns(6), _ns(9)])
    ids, ctx, _ = _ns_run(pages, known_ids=set(), watermark=_ns(9))

    assert sorted(ids) == [_ns(1), _ns(5), _ns(6), _ns(9)]
    assert ctx.state["skipped_known"] == 0


def test_netshort_cap_goes_to_unseen_titles_then_the_longest_unseen_stale_ones() -> None:
    """THE regression. With every due title ordered newest-id-first, a capped
    run refreshed the same newest stale titles each time they came due again
    and never reached the older ones. Brand-new titles still go first; after
    them the queue is `stale_order`, longest-unseen first -- NOT id order."""
    stale_order = {_ns(7): 0, _ns(2): 1, _ns(9): 2, _ns(4): 3}
    pages = _ns_pages([_ns(9), _ns(20), _ns(2), _ns(5)], [_ns(7), _ns(21), _ns(4)])

    ids, ctx, _ = _ns_run(pages, known_ids={_ns(5)}, stale_order=stale_order,
                          max_items=4)

    assert ids == [_ns(21), _ns(20), _ns(7), _ns(2)]
    assert ctx.state["skipped_known"] == 1

    everything, _, _ = _ns_run(pages, known_ids={_ns(5)}, stale_order=stale_order)
    assert everything == [_ns(21), _ns(20), _ns(7), _ns(2), _ns(9), _ns(4)]


def test_netshort_a_capped_refresh_queue_rotates_instead_of_starving() -> None:
    """Run it the way the nights go: whatever one run refreshes is fresh for
    the next. Every stale title is reached, oldest first, none twice."""
    queue = [_ns(n) for n in (3, 8, 1, 6, 4, 7)]  # longest-unseen first
    pages = _ns_pages([_ns(n) for n in range(1, 9)])
    fresh = {_ns(2), _ns(5)}
    nights: list[list[str]] = []

    for _ in range(3):
        due = [i for i in queue if i not in fresh]
        ids, _, _ = _ns_run(pages, known_ids=set(fresh), max_items=2,
                            stale_order={i: rank for rank, i in enumerate(due)})
        nights.append(ids)
        fresh |= set(ids)

    assert nights == [[_ns(3), _ns(8)], [_ns(1), _ns(6)], [_ns(4), _ns(7)]]


def test_netshort_watermark_comparison_is_numeric() -> None:
    """The id pattern admits 15 to 25 digits. As TEXT a 20-digit id sorts below
    a 19-digit one, so a string comparison would skip the newest title in the
    catalogue as "older than the watermark" and publish the wrong marker."""
    nineteen = "9" * 19
    twenty = "1" + "0" * 19
    older = "8" + "0" * 18
    assert twenty < nineteen, "the premise: text order is the wrong order"

    ids, ctx, _ = _ns_run(_ns_pages([older, twenty, nineteen]), watermark=nineteen)

    assert ids == [twenty]
    assert ctx.marks[-1] == twenty


def test_netshort_with_no_known_ids_and_no_watermark_takes_everything() -> None:
    """A first-ever incremental has nothing to compare against. The cap, not a
    guess, is what bounds it."""
    everything = [_ns(n) for n in range(1, 5)]
    ids, ctx, _ = _ns_run(_ns_pages(everything))

    assert sorted(ids) == everything
    assert ctx.state["skipped_known"] == 0


def test_netshort_incremental_stops_when_cancelled_mid_handover() -> None:
    """Covers the max-runtime stop too: the runner folds its deadline into
    `cancelled()`, so one check serves both."""
    everything = [_ns(n) for n in range(1, 11)]
    # One check per sitemap file, then one before each ref.
    ids, _, _ = _ns_run(_ns_pages(everything), cancel_after_checks=4)

    assert len(ids) == 3


def test_netshort_incremental_stops_fetching_sitemaps_when_cancelled() -> None:
    pages = _ns_pages([_ns(1)], [_ns(2)], [_ns(3)])
    ids, _, fetcher = _ns_run(pages, cancel_after_checks=1)

    assert ids == []
    assert "https://netshort.com/site_play_2.xml" not in fetcher.requested


def test_netshort_incremental_still_skips_the_genre_walk() -> None:
    _, _, fetcher = _ns_run(_ns_pages([_ns(1)]), known_ids={_ns(1)})
    assert not any("/drama/" in url for url in fetcher.requested)


def test_netshort_full_ignores_known_ids_and_the_watermark() -> None:
    """FULL exists to re-read the whole catalogue. Filtering it by what is
    already known would turn the weekly completeness pass into a no-op."""
    everything = [_ns(n) for n in range(1, 5)]
    ids, ctx, fetcher = _ns_run(
        _ns_pages(everything), mode=Mode.FULL,
        known_ids=set(everything), watermark=_ns(99),
    )

    assert set(everything) <= set(ids)
    assert "3000000000000000001" in ids, "the genre route still runs"
    assert "https://netshort.com/drama/Genre-2000000000000000001" in fetcher.requested
    assert "skipped_known" not in ctx.state


def test_netshort_discover_tolerates_a_context_without_known_ids() -> None:
    """The CLI and older stubs build contexts with no `known_ids` at all."""

    class _Bare:
        def __init__(self, fetcher) -> None:
            self.fetcher, self.max_items, self.watermark = fetcher, 0, None

        def set_watermark(self, value: str) -> None:
            pass

        def progress(self, *a, **k) -> None:
            pass

        def cancelled(self) -> bool:
            return False

    refs = list(netshort.discover(_Bare(_NsFetcher(_ns_pages([_ns(1)]))), Mode.INCREMENTAL))
    assert [r.external_id for r in refs] == [_ns(1)]


# =============================================================================
# GoodShort
# =============================================================================


def _gs(n: int) -> str:
    return f"show-{n}-{31_000_000_000 + n}"


def _browse_html(ids: list[str], next_page: int | None) -> str:
    link = (
        f'<link rel="next" href="/dramas/playlets?page={next_page}">'
        if next_page else ""
    )
    anchors = "".join(f'<a href="/drama/{i}">x</a>' for i in ids)
    return (
        f"<html><head>{link}"
        '<script type="application/ld+json">{"@type":"ItemList",'
        '"itemListElement":[]}</script></head>'
        f"<body>{anchors}</body></html>"
    )


class _GsFetcher:
    """Serves browse page N from a function, so a test can describe a listing
    of any length -- including one whose pages are reshuffled samples."""

    def __init__(self, page_ids, last_page: int) -> None:
        self.page_ids = page_ids
        self.last_page = last_page
        self.requested: list[str] = []

    def get(self, url: str, classify=None) -> _Result:
        self.requested.append(url)
        match = re.search(r"[?&]page=(\d+)", url)
        page = int(match.group(1)) if match else 1
        if page > self.last_page:
            return _Result(RawDoc(url=url, status=404, headers={}, body=b"gone"), ok=False)
        body = _browse_html(
            self.page_ids(page), page + 1 if page < self.last_page else None
        )
        doc = RawDoc(url=url, status=200, headers={"content-type": "text/html"},
                     body=body.encode())
        return _Result(doc, ok=classify is None or classify(doc) is Verdict.OK)


def _gs_run(page_ids, last_page, mode=Mode.INCREMENTAL, **ctx_kwargs):
    fetcher = _GsFetcher(page_ids, last_page)
    ctx = _Ctx(fetcher, **ctx_kwargs)
    refs = list(goodshort.discover(ctx, mode))
    return [r.external_id for r in refs], ctx, fetcher


def test_the_goodshort_stub_pages_parse_the_way_real_ones_do() -> None:
    """Guards the tests below: if the stub stopped parsing, every "nothing was
    yielded" assertion in this file would pass for the wrong reason."""
    fetcher = _GsFetcher(lambda page: [_gs(1), _gs(2)], last_page=2)
    first = fetcher.get(goodshort.browse_url(1), classify=goodshort.classify)

    assert first.ok
    assert [r.external_id for r in goodshort.parse_listing(first.doc)] == [_gs(1), _gs(2)]
    assert goodshort.next_page_url(first.doc) == goodshort.browse_url(2)
    assert goodshort.next_page_url(
        fetcher.get(goodshort.browse_url(2), classify=goodshort.classify).doc
    ) is None


def test_goodshort_incremental_hands_over_only_unknown_titles() -> None:
    pages = {1: [_gs(1), _gs(2), _gs(3)], 2: [_gs(4), _gs(5), _gs(6)]}
    ids, ctx, _ = _gs_run(lambda p: pages[p], 2,
                          known_ids={_gs(1), _gs(2), _gs(3), _gs(5)})

    assert ids == [_gs(4), _gs(6)]
    assert all(i not in ctx.known_ids for i in ids)
    assert ctx.state["skipped_known"] == 4


def test_goodshort_shuffled_pages_of_known_titles_stop_the_run() -> None:
    """THE regression. Every page is a fresh shuffled sample of titles the
    database already holds. The old stop compared against this run's own seen
    set, which a shuffle keeps feeding, so it walked every page; comparing
    against what is KNOWN ends the run after a few pages."""
    catalogue = [_gs(n) for n in range(1, 201)]
    rng = random.Random(7)
    ids, ctx, fetcher = _gs_run(
        lambda page: rng.sample(catalogue, 24), 218,
        known_ids=set(catalogue), watermark=_gs(1),
    )

    assert ids == [], "nothing new means nothing fetched"
    assert len(fetcher.requested) == goodshort.STALE_PAGE_LIMIT
    assert ctx.state["skipped_known"] > 0


def test_goodshort_one_all_known_page_is_not_the_end() -> None:
    """Stale pages must be CONSECUTIVE to count. On a shuffled listing a single
    all-known page is sampling noise, and a new title can sit right behind it."""
    known = [_gs(n) for n in range(1, 50)]
    new = _gs(900)

    def page_ids(page: int) -> list[str]:
        ids = known[(page - 1) * 4: page * 4]
        return ids + [new] if page == 3 else ids

    ids, _, fetcher = _gs_run(page_ids, 12, known_ids=set(known))

    assert ids == [new]
    # Two stale pages, the productive one resets the count, then three more.
    assert len(fetcher.requested) == 3 + goodshort.STALE_PAGE_LIMIT


def test_goodshort_incremental_page_cap_holds_even_when_every_page_is_new() -> None:
    """The other bound: a listing that never stops producing unknown titles
    (a first run, a cleared database) must not walk all 218 pages."""
    ids, _, fetcher = _gs_run(lambda page: [_gs(page)], 218)

    assert len(fetcher.requested) == goodshort.INCREMENTAL_MAX_PAGES
    assert len(ids) == goodshort.INCREMENTAL_MAX_PAGES


def test_goodshort_cap_counts_refs_handed_over_not_ids_skipped() -> None:
    known = [_gs(n) for n in range(1, 21)]
    new = [_gs(n) for n in range(500, 510)]
    ids, _, _ = _gs_run(lambda page: known + new, 1, known_ids=set(known), max_items=3)

    assert ids == new[:3], "twenty skipped ids must not spend a cap of three"


def test_goodshort_cap_stops_the_page_walk() -> None:
    ids, ctx, fetcher = _gs_run(lambda page: [_gs(page * 10 + k) for k in range(4)],
                                50, max_items=6)

    assert len(ids) == 6
    assert len(fetcher.requested) == 2
    assert ctx.marks, "an early return must not lose the watermark"


def test_goodshort_falls_back_to_the_watermark_without_known_ids() -> None:
    """With no known_ids the stored marker is all there is: stop on reaching it."""
    pages = {1: [_gs(1), _gs(2)], 2: [_gs(3), _gs(4), _gs(5)], 3: [_gs(6)]}
    ids, _, fetcher = _gs_run(lambda p: pages[p], 3, watermark=_gs(4))

    assert ids == [_gs(1), _gs(2), _gs(3)]
    assert len(fetcher.requested) == 2, "page 3 is past the marker"


def test_goodshort_an_empty_known_set_does_not_fall_back_to_the_watermark() -> None:
    """Same pages and marker as the fallback test above, but the caller DID
    look and found nothing fresh. Stopping at the marker then would leave every
    stale title behind it unrefreshed."""
    pages = {1: [_gs(1), _gs(2)], 2: [_gs(3), _gs(4), _gs(5)], 3: [_gs(6)]}
    ids, ctx, fetcher = _gs_run(lambda p: pages[p], 3,
                                known_ids=set(), watermark=_gs(4))

    assert ids == [_gs(n) for n in range(1, 7)]
    assert len(fetcher.requested) == 3
    assert ctx.state["skipped_known"] == 0


def test_goodshort_ignores_the_watermark_once_known_ids_are_supplied() -> None:
    """One marker on a shuffled listing can sit on any page. With known_ids
    available it must not cut the run short ahead of genuinely new titles."""
    pages = {1: [_gs(1), _gs(2), _gs(3)]}
    ids, _, _ = _gs_run(lambda p: pages[p], 1, known_ids={_gs(1)}, watermark=_gs(1))

    assert ids == [_gs(2), _gs(3)]


def test_goodshort_incremental_records_the_first_listed_id_as_the_watermark() -> None:
    """Even when that title is already known and therefore not handed over."""
    pages = {1: [_gs(7), _gs(8)]}
    ids, ctx, _ = _gs_run(lambda p: pages[p], 1, known_ids={_gs(7)})

    assert ids == [_gs(8)]
    assert ctx.marks == [_gs(7)]


def test_goodshort_incremental_stops_when_cancelled() -> None:
    ids, _, fetcher = _gs_run(lambda page: [_gs(page)], 50, cancel_after_checks=2)

    assert len(fetcher.requested) == 2
    assert len(ids) == 2


def test_goodshort_incremental_does_not_repeat_a_title_within_a_run() -> None:
    """A shuffle serves the same unknown title on several pages."""
    ids, _, _ = _gs_run(lambda page: [_gs(1), _gs(2)], 5)
    assert ids == [_gs(1), _gs(2)]


def test_goodshort_full_is_unchanged_by_known_ids() -> None:
    """FULL still samples the whole listing over repeated passes, and still
    hands over titles the database already holds."""
    pages = {1: [_gs(1), _gs(2)], 2: [_gs(3)]}
    ids, ctx, fetcher = _gs_run(
        lambda p: pages[p], 2, mode=Mode.FULL,
        known_ids={_gs(1), _gs(2), _gs(3)}, watermark=_gs(1),
    )

    assert ids == [_gs(1), _gs(2), _gs(3)]
    assert len(fetcher.requested) == 4, "one productive pass, one that saturates"
    assert goodshort.MAX_PASSES == 6
    assert "skipped_known" not in ctx.state


def test_goodshort_full_is_not_bounded_by_the_incremental_page_cap() -> None:
    pages = goodshort.INCREMENTAL_MAX_PAGES + 5
    ids, _, _ = _gs_run(lambda page: [_gs(page)], pages, mode=Mode.FULL)
    assert len(ids) == pages


# =============================================================================
# The run context
# =============================================================================


def test_a_context_without_a_budget_never_times_out() -> None:
    for budget in (None, 0, -5):
        ctx = RunContext(fetcher=None, max_runtime_seconds=budget,
                         started_monotonic=time.monotonic() - 10_000)
        assert ctx.deadline_exceeded() is False
        assert ctx.cancelled() is False
        assert ctx.timed_out is False


def test_a_context_inside_its_budget_keeps_running() -> None:
    ctx = RunContext(fetcher=None, max_runtime_seconds=3600)
    assert ctx.deadline_exceeded() is False
    assert ctx.cancelled() is False


def test_a_spent_budget_stops_the_run_and_says_why() -> None:
    ctx = RunContext(fetcher=None, max_runtime_seconds=60,
                     started_monotonic=time.monotonic() - 61)

    assert ctx.timed_out is False, "not latched until something checks"
    assert ctx.cancelled() is True
    assert ctx.deadline_exceeded() is True
    assert ctx.timed_out is True


def test_timed_out_stays_set_once_latched() -> None:
    ctx = RunContext(fetcher=None, max_runtime_seconds=60,
                     started_monotonic=time.monotonic() - 61)
    assert ctx.deadline_exceeded() is True

    ctx.started_monotonic = time.monotonic()  # the clock "recovers"
    assert ctx.deadline_exceeded() is True


def test_a_plain_cancel_is_not_reported_as_a_timeout() -> None:
    """The two must stay distinguishable: one is an operator's decision, the
    other is a run that got stuck."""
    ctx = RunContext(fetcher=None, max_runtime_seconds=3600)
    ctx.cancel()

    assert ctx.cancelled() is True
    assert ctx.timed_out is False


def test_freshness_fields_default_to_unknown_not_empty() -> None:
    """None is "nobody looked"; an empty set is "looked, nothing is fresh".
    A default of set() made the two indistinguishable."""
    ctx = RunContext(fetcher=None)
    assert ctx.known_ids is None
    assert ctx.stale_order is None


# =============================================================================
# The catalogue job: filling known_ids, the cap backstop, the stats
# =============================================================================


class _StubFetcher:
    verdicts: dict = {}


class _Module:
    """An adapter that yields a fixed list and records what it was told."""

    KEY, STUDIO_NAME = "netshort", "NetShort"
    BASE_URL = "https://netshort.com"
    WATCH_URL_TEMPLATE = "https://netshort.com/full-episodes/{external_id}"

    def __init__(self, ids: list[str], skipped: int | None = None) -> None:
        self.ids = ids
        self.skipped = skipped
        self.known_at_discovery: set[str] | None = None

    def preflight(self, ctx) -> None:
        pass

    def discover(self, ctx, mode):
        self.known_at_discovery = (
            None if ctx.known_ids is None else set(ctx.known_ids)
        )
        if self.skipped is not None:
            ctx.state["skipped_known"] = self.skipped
        for external_id in self.ids:
            yield Ref(external_id=external_id)


@pytest.fixture
def session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/inc.db", future=True)
    Base.metadata.create_all(engine)
    with Session(engine, future=True) as s:
        yield s


def _seed(session, key: str, seen: dict[str, datetime]) -> int:
    """One title per external_id on source `key`, last seen at the given time."""
    source, studio = ensure_source(
        session, key, key.title(), f"https://{key}.test",
        f"https://{key}.test/{{external_id}}",
    )
    for n, (external_id, when) in enumerate(seen.items()):
        ingest_record(session, source, studio, SourceRecord(
            external_id=external_id,
            title=f"{key} unrelated story number {n} {external_id}",
        ))
        session.flush()
        session.execute(
            update(TitleSource)
            .where(TitleSource.source_id == source.id,
                   TitleSource.external_id == external_id)
            .values(last_seen=when)
        )
    session.commit()
    return source.id


def test_fresh_ids_are_those_seen_inside_the_window(session) -> None:
    now = datetime.now(UTC)
    source_id = _seed(session, "netshort", {
        "today": now - timedelta(hours=1),
        "six-days": now - timedelta(days=6),
        "eight-days": now - timedelta(days=8),
        "ancient": now - timedelta(days=400),
    })

    assert fresh_external_ids(session, source_id, 7) == {"today", "six-days"}
    assert fresh_external_ids(session, source_id, 30) == {"today", "six-days", "eight-days"}


def test_fresh_ids_are_scoped_to_one_source(session) -> None:
    """Two platforms can publish the same external id; one being fresh says
    nothing about the other."""
    now = datetime.now(UTC)
    netshort_id = _seed(session, "netshort", {"shared": now - timedelta(days=30)})
    goodshort_id = _seed(session, "goodshort", {"shared": now})

    assert fresh_external_ids(session, netshort_id, 7) == set()
    assert fresh_external_ids(session, goodshort_id, 7) == {"shared"}


def test_a_zero_window_disables_the_freshness_skip(session) -> None:
    source_id = _seed(session, "netshort", {"today": datetime.now(UTC)})
    assert fresh_external_ids(session, source_id, 0) == set()


def test_fresh_ids_handle_naive_and_aware_timestamps_alike(session) -> None:
    """SQLite hands `last_seen` back naive and Postgres hands it back aware.
    Both shapes must compare against an aware cutoff without raising, and a
    naive value is read as UTC."""
    now = datetime.now(UTC)
    source_id = _seed(session, "netshort", {
        "naive-fresh": (now - timedelta(days=1)).replace(tzinfo=None),
        "aware-fresh": now - timedelta(days=1),
        "naive-stale": (now - timedelta(days=9)).replace(tzinfo=None),
        "aware-stale": now - timedelta(days=9),
    })

    assert fresh_external_ids(session, source_id, 7, now=now) == {
        "naive-fresh", "aware-fresh",
    }

    class _Rows:
        """What Postgres returns: aware datetimes, straight from the driver."""

        def execute(self, _statement):
            return [("pg-fresh", now - timedelta(days=2)),
                    ("pg-stale", now - timedelta(days=20)),
                    ("pg-null", None)]

    assert fresh_external_ids(_Rows(), source_id, 7, now=now) == {"pg-fresh"}


def test_an_incremental_run_tells_the_adapter_what_is_fresh(session, monkeypatch) -> None:
    monkeypatch.setattr(catalog.settings, "incremental_fresh_days", 7)
    now = datetime.now(UTC)
    _seed(session, "netshort", {
        "fresh": now - timedelta(days=2), "stale": now - timedelta(days=20),
    })
    module = _Module([])
    ctx = RunContext(fetcher=_StubFetcher())

    run_catalog_sync(module, session, ctx, Mode.INCREMENTAL, fetch_details=False)

    assert module.known_at_discovery == {"fresh"}
    assert ctx.known_ids == {"fresh"}


def test_the_freshness_window_is_read_from_settings(session, monkeypatch) -> None:
    monkeypatch.setattr(catalog.settings, "incremental_fresh_days", 30)
    now = datetime.now(UTC)
    _seed(session, "netshort", {
        "fresh": now - timedelta(days=2), "older": now - timedelta(days=20),
    })
    module = _Module([])

    run_catalog_sync(module, session, RunContext(fetcher=_StubFetcher()),
                     Mode.INCREMENTAL, fetch_details=False)

    assert module.known_at_discovery == {"fresh", "older"}


def test_known_ids_a_caller_supplied_are_left_alone(session, monkeypatch) -> None:
    monkeypatch.setattr(catalog.settings, "incremental_fresh_days", 7)
    _seed(session, "netshort", {"fresh": datetime.now(UTC)})
    module = _Module([])
    ctx = RunContext(fetcher=_StubFetcher(), known_ids={"mine"})

    run_catalog_sync(module, session, ctx, Mode.INCREMENTAL, fetch_details=False)

    assert module.known_at_discovery == {"mine"}


def test_a_full_run_is_never_given_known_ids(session, monkeypatch) -> None:
    monkeypatch.setattr(catalog.settings, "incremental_fresh_days", 7)
    _seed(session, "netshort", {"fresh": datetime.now(UTC)})
    module = _Module(["anything"])

    run_catalog_sync(module, session, RunContext(fetcher=_StubFetcher()),
                     Mode.FULL, fetch_details=False)

    assert module.known_at_discovery is None


def test_stale_titles_are_queued_longest_unseen_first(session) -> None:
    """Oldest `last_seen` first, whatever order the rows come back in. Sorted
    here and not in SQL: SQLite and Postgres disagree on where NULLs go."""
    now = datetime.now(UTC)
    source_id = _seed(session, "netshort", {
        "fresh": now - timedelta(days=1),
        "nine-days": now - timedelta(days=9),
        "ancient": now - timedelta(days=400),
        "naive-month": (now - timedelta(days=30)).replace(tzinfo=None),
    })

    fresh, stale_order = catalog.classify_freshness(session, source_id, 7, now=now)

    assert fresh == {"fresh"}
    assert stale_order == {"ancient": 0, "naive-month": 1, "nine-days": 2}

    class _Rows:
        """Aware datetimes as Postgres returns them, and a NULL -- which the
        column forbids today, but which must sort first rather than raise."""

        def execute(self, _statement):
            return [("pg-recent", now - timedelta(days=8)),
                    ("pg-null", None),
                    ("pg-old", now - timedelta(days=80)),
                    ("pg-fresh", now)]

    assert catalog.classify_freshness(_Rows(), source_id, 7, now=now) == (
        {"pg-fresh"}, {"pg-null": 0, "pg-old": 1, "pg-recent": 2},
    )


def test_a_zero_window_queues_every_title_and_reports_none_fresh(session) -> None:
    now = datetime.now(UTC)
    source_id = _seed(session, "netshort", {
        "today": now, "last-week": now - timedelta(days=7),
    })

    fresh, stale_order = catalog.classify_freshness(session, source_id, 0, now=now)

    assert fresh == set()
    assert stale_order == {"last-week": 0, "today": 1}


def test_an_incremental_run_hands_the_adapter_the_refresh_queue(
    session, monkeypatch
) -> None:
    monkeypatch.setattr(catalog.settings, "incremental_fresh_days", 7)
    now = datetime.now(UTC)
    _seed(session, "netshort", {
        "fresh": now - timedelta(days=2),
        "stale": now - timedelta(days=20),
        "staler": now - timedelta(days=90),
    })
    ctx = RunContext(fetcher=_StubFetcher())

    run_catalog_sync(_Module([]), session, ctx, Mode.INCREMENTAL, fetch_details=False)

    assert ctx.known_ids == {"fresh"}
    assert ctx.stale_order == {"staler": 0, "stale": 1}


def test_an_empty_known_set_from_a_caller_is_an_answer_and_is_left_alone(
    session, monkeypatch
) -> None:
    monkeypatch.setattr(catalog.settings, "incremental_fresh_days", 7)
    _seed(session, "netshort", {"fresh": datetime.now(UTC)})
    module = _Module([])
    ctx = RunContext(fetcher=_StubFetcher(), known_ids=set())

    run_catalog_sync(module, session, ctx, Mode.INCREMENTAL, fetch_details=False)

    assert module.known_at_discovery == set()
    assert ctx.stale_order is None


@pytest.mark.parametrize("fresh_days", [0, 7])
def test_end_to_end_nothing_fresh_still_refreshes_titles_below_the_watermark(
    session, monkeypatch, fresh_days
) -> None:
    """The seam for the empty-set defect: the job finds nothing fresh -- the
    window is off, or every title went stale during an outage -- and hands the
    REAL adapter an empty set alongside a stored watermark. Every title the
    database holds sits at or below that watermark, and every one is due."""
    monkeypatch.setattr(catalog.settings, "incremental_fresh_days", fresh_days)
    now = datetime.now(UTC)
    _seed(session, "netshort", {
        _ns(1): now - timedelta(days=30),
        _ns(2): now - timedelta(days=60),
    })

    class _Fetcher(_NsFetcher):
        verdicts: dict = {}

    ctx = RunContext(fetcher=_Fetcher(_ns_pages([_ns(1), _ns(2)])), watermark=_ns(2))
    stats = run_catalog_sync(netshort, session, ctx, Mode.INCREMENTAL,
                             fetch_details=False)

    assert ctx.known_ids == set()
    assert stats["discovered"] == 2
    assert stats["skipped_known"] == 0


def test_skipped_known_is_reported_without_disturbing_existing_stats(session) -> None:
    module = _Module(["a", "b"], skipped=41)
    stats = run_catalog_sync(module, session, RunContext(fetcher=_StubFetcher()),
                             Mode.INCREMENTAL, fetch_details=False)

    assert stats["skipped_known"] == 41
    assert stats["discovered"] == 2
    for key in ("discovered", "created", "updated", "details_fetched",
                "quarantined", "indexed", "verdicts"):
        assert key in stats, key


def test_skipped_known_is_zero_when_the_adapter_reports_nothing(session) -> None:
    stats = run_catalog_sync(_Module(["a"]), session, RunContext(fetcher=_StubFetcher()),
                             Mode.INCREMENTAL, fetch_details=False)
    assert stats["skipped_known"] == 0


def test_the_job_caps_an_adapter_that_does_not_cap_itself(session) -> None:
    module = _Module([f"id-{n}" for n in range(10)])
    ctx = RunContext(fetcher=_StubFetcher(), max_items=3)

    stats = run_catalog_sync(module, session, ctx, Mode.INCREMENTAL, fetch_details=False)

    assert stats["discovered"] == 3


def test_an_uncapped_job_takes_everything(session) -> None:
    module = _Module([f"id-{n}" for n in range(10)])
    stats = run_catalog_sync(module, session, RunContext(fetcher=_StubFetcher()),
                             Mode.INCREMENTAL, fetch_details=False)
    assert stats["discovered"] == 10


def test_the_job_stops_when_the_time_budget_is_spent(session) -> None:
    module = _Module([f"id-{n}" for n in range(10)])
    ctx = RunContext(fetcher=_StubFetcher(), max_runtime_seconds=60,
                     started_monotonic=time.monotonic() - 61)

    stats = run_catalog_sync(module, session, ctx, Mode.INCREMENTAL, fetch_details=False)

    assert stats["discovered"] == 0
    assert ctx.timed_out is True


def test_end_to_end_netshort_incremental_skips_what_the_database_holds(
    session, monkeypatch
) -> None:
    """The seam between the two halves: the job loads fresh ids from the
    database, and the REAL adapter acts on them."""
    monkeypatch.setattr(catalog.settings, "incremental_fresh_days", 7)
    now = datetime.now(UTC)
    _seed(session, "netshort", {
        _ns(1): now - timedelta(days=1),      # fresh: skipped
        _ns(2): now - timedelta(days=30),     # stale: due a refresh
    })

    class _Fetcher(_NsFetcher):
        verdicts: dict = {}

    ctx = RunContext(fetcher=_Fetcher(_ns_pages([_ns(1), _ns(2), _ns(3)])))
    stats = run_catalog_sync(netshort, session, ctx, Mode.INCREMENTAL,
                             fetch_details=False)

    assert stats["discovered"] == 2, "the stale title and the new one"
    assert stats["skipped_known"] == 1
    assert ctx.new_watermark == _ns(3)


# =============================================================================
# The cap and the watermark: a capped run made no promise about the rest
# =============================================================================


def test_a_run_that_hits_the_cap_says_so(session) -> None:
    module = _Module([f"id-{n}" for n in range(10)])
    ctx = RunContext(fetcher=_StubFetcher(), max_items=3)

    stats = run_catalog_sync(module, session, ctx, Mode.INCREMENTAL, fetch_details=False)

    assert ctx.cap_reached is True
    assert stats["cap_reached"] is True


def test_a_run_that_finishes_below_the_cap_does_not_claim_it(session) -> None:
    module = _Module([f"id-{n}" for n in range(2)])
    ctx = RunContext(fetcher=_StubFetcher(), max_items=3)

    stats = run_catalog_sync(module, session, ctx, Mode.INCREMENTAL, fetch_details=False)

    assert ctx.cap_reached is False
    assert "cap_reached" not in stats


def test_an_adapter_that_caps_itself_is_still_seen_to_hit_the_cap(session) -> None:
    """The real adapters return AT the cap, so the job's own backstop never
    fires for them. Judging by the backstop alone missed exactly the sources
    the cap exists for."""

    class _Fetcher(_NsFetcher):
        verdicts: dict = {}

    ctx = RunContext(
        fetcher=_Fetcher(_ns_pages([_ns(n) for n in range(1, 8)])), max_items=3
    )
    stats = run_catalog_sync(netshort, session, ctx, Mode.INCREMENTAL,
                             fetch_details=False)

    assert stats["discovered"] == 3
    assert ctx.new_watermark == _ns(7), "the adapter records the newest id LISTED"
    assert ctx.cap_reached is True, "...which is why the runner must not save it"


class _Backlog:
    """A source listing `total` titles, newest-id watermark recorded up front
    the way the real adapters do, handing over whatever is not already known."""

    KEY, STUDIO_NAME = "netshort", "NetShort"
    BASE_URL = "https://netshort.com"
    WATCH_URL_TEMPLATE = "https://netshort.com/full-episodes/{external_id}"

    NAMES = ("Amber", "Basalt", "Cobalt", "Dune", "Ember", "Flint", "Garnet", "Heath")

    def __init__(self, total: int) -> None:
        self.total = total
        self.handed: list[list[str]] = []

    def preflight(self, ctx) -> None:
        pass

    def discover(self, ctx, mode):
        ctx.set_watermark(f"t{self.total - 1}")
        self.handed.append([])
        for n in range(self.total):
            external_id = f"t{n}"
            if external_id in (ctx.known_ids or ()):
                continue
            yield Ref(external_id=external_id)

    def fetch_detail(self, ctx, ref):
        self.handed[-1].append(ref.external_id)
        return ref.external_id

    def parse_detail(self, doc):
        n = int(doc[1:])
        return SourceRecord(external_id=doc, title=f"{self.NAMES[n]} Backlog {doc}")


@pytest.fixture
def worker(tmp_path, monkeypatch):
    """`run_job` against a throwaway database, with netshort as source 1."""
    import contextlib
    import signal

    from sqlalchemy.orm import sessionmaker

    from app.jobs import runner
    from app.models import Source

    engine = create_engine(f"sqlite:///{tmp_path}/run.db", future=True,
                           connect_args={"timeout": 30})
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
    monkeypatch.setattr(runner.settings, "incremental_max_items", 3)
    monkeypatch.setattr(runner.settings, "incremental_fresh_days", 7)
    monkeypatch.setattr(runner.settings, "max_run_seconds", 3600)

    previous = signal.getsignal(signal.SIGTERM)  # run_job installs its own
    try:
        yield Sess
    finally:
        signal.signal(signal.SIGTERM, previous)
        engine.dispose()


def _run_job(Sess, monkeypatch, module, job_type=None):
    """One run through the real runner. Returns (state, stats, watermark)."""
    import json

    from app.jobs import runner, scheduler
    from app.models import JobType, SourceState, SyncRun

    monkeypatch.setattr(runner, "_load", lambda key: module)
    with Sess() as s:
        run_id = scheduler.create_run(
            s, "netshort", job_type or JobType.INCREMENTAL, manual=True
        ).id
    runner.run_job(run_id)
    with Sess() as s:
        run = s.get(SyncRun, run_id)
        state = s.query(SourceState).filter_by(source_id=1).one()
        return run.state, json.loads(run.stats_json), state.watermark


def test_a_capped_incremental_does_not_advance_the_watermark(
    worker, monkeypatch
) -> None:
    """THE regression. The run succeeds -- it did what the cap allowed -- but
    the adapter's watermark is the newest id it LISTED, four titles past the
    last one it handed over. Saving it promised those four were processed."""
    from app.models import RunState

    state, stats, watermark = _run_job(worker, monkeypatch, _Backlog(7))

    assert state == RunState.SUCCEEDED
    assert stats["discovered"] == 3
    assert stats["cap_reached"] is True
    assert stats["watermark"] == "t6", "still reported, for the dashboard"
    assert watermark is None, "but not saved"


def test_an_incremental_below_the_cap_advances_the_watermark(
    worker, monkeypatch
) -> None:
    from app.models import RunState

    state, stats, watermark = _run_job(worker, monkeypatch, _Backlog(2))

    assert state == RunState.SUCCEEDED
    assert stats["discovered"] == 2
    assert "cap_reached" not in stats
    assert watermark == "t1"


def test_capped_runs_drain_the_backlog_and_then_the_watermark_moves(
    worker, monkeypatch
) -> None:
    """Seven titles, a cap of three. Each run skips what the last one ingested
    and takes the next slice; the watermark holds until a run reaches the end."""
    module = _Backlog(7)

    marks = [_run_job(worker, monkeypatch, module)[2] for _ in range(3)]

    assert module.handed == [
        ["t0", "t1", "t2"],
        ["t3", "t4", "t5"],
        ["t6"],
    ]
    assert marks == [None, None, "t6"]


def test_a_capped_full_crawl_is_not_held_back_by_the_incremental_rule(
    worker, monkeypatch
) -> None:
    """Scope: the rule is for incremental runs. A full crawl capped by
    `max_items` while parsers are proven keeps its existing behaviour."""
    from app.jobs import runner
    from app.models import JobType

    monkeypatch.setattr(runner.settings, "max_items", 3)

    _, stats, watermark = _run_job(
        worker, monkeypatch, _Backlog(7), JobType.FULL_CATALOG
    )

    assert stats["discovered"] == 3
    assert watermark == "t6"
