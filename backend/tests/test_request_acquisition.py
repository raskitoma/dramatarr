from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.errors import AppError
from app.models import Job, JobStatus, JobType, RequestStatus, SeriesRequest
from app.schemas.requests import RequestPatchIn
from app.services import request_acquisition as service
from app.services.requests import update


@pytest.fixture
async def series_request(db, viewer_user):
    row = SeriesRequest(
        user_id=viewer_user.id,
        title="The Dragon King",
        dedupe_key="test-dragon",
        source_url="https://www.reelshort.com/movie/abc",
    )
    db.add(row)
    await db.commit()
    return row


async def test_approval_queues_provider_search_with_language_and_review(
    db, admin_user, series_request
):
    await update(
        db, admin_user, series_request.id, RequestPatchIn(status="approved", languages=["fr", "es"])
    )
    job = await service.latest_job(db, series_request.id)
    assert job.type == JobType.FIND_SOURCE
    assert job.payload["languages"] == ["fr", "es"]
    assert job.payload["reviewBeforeDownload"] is True
    assert job.payload["sourceUrl"] == series_request.source_url
    await update(db, admin_user, series_request.id, RequestPatchIn(admin_note="Note"))
    assert len(list(await db.scalars(select(Job)))) == 1


async def test_declining_cancels_queued_acquisition(db, admin_user, series_request):
    await update(db, admin_user, series_request.id, RequestPatchIn(status="approved"))
    await update(db, admin_user, series_request.id, RequestPatchIn(status="declined"))
    job = await service.latest_job(db, series_request.id)
    assert job.status == JobStatus.CANCELED
    assert job.cancel_requested


@pytest.mark.parametrize(
    "review,id_match,expected", [(True, True, False), (False, True, True), (False, False, False)]
)
async def test_discovery_requires_review_unless_exact_published_id_matches(
    db,
    series_request,
    monkeypatch,
    review,
    id_match,
    expected,
):
    series_request.status = RequestStatus.APPROVED
    job = await service.queue_search(
        db, series_request, created_by=None, languages=["es", "en"], review=review
    )
    await db.commit()
    candidate = {
        "title": "El Rey Dragón",
        "url": "https://reelshort.dramafren.org/index.php?page=watch&id=abc&lang=es",
        "provider": "reelshort",
        "language": "es",
        "idMatch": id_match,
    }

    async def events(ctx, operation, body, overall_timeout=None):
        assert operation == "discover"
        assert body["sourceUrl"] == series_request.source_url
        yield {"kind": "complete", "candidates": [candidate], "errors": []}

    monkeypatch.setattr(service, "engine_events", events)

    async def progress(*args):
        await db.commit()

    ctx = SimpleNamespace(job=job, session=db, progress=progress, cancelled=lambda: False)
    await service.handle_find_source(ctx)
    jobs = list(await db.scalars(select(Job).where(Job.type == JobType.DOWNLOAD_SERIES)))
    assert bool(jobs) == expected
    assert job.payload["acquisition"]["stage"] == "awaiting_review"
    if expected:
        assert jobs[0].payload["language"] == "es"


async def test_confirmation_must_use_a_saved_result_and_preserves_selected_language(
    db, series_request
):
    series_request.status = RequestStatus.APPROVED
    job = await service.queue_search(db, series_request, created_by=None)
    job.status = JobStatus.SUCCEEDED
    url = "https://reelshort.dramafren.org/index.php?page=watch&id=abc&lang=pt"
    job.payload = {
        **job.payload,
        "candidates": [{"url": url, "language": "pt", "provider": "reelshort"}],
    }
    await db.commit()
    with pytest.raises(AppError):
        await service.confirm_candidate(
            db,
            series_request,
            job,
            "https://reelshort.dramafren.org/index.php?page=watch&id=other",
            None,
        )
    download = await service.confirm_candidate(db, series_request, job, url, None)
    await db.commit()
    assert download.payload["language"] == "pt"
    again = await service.confirm_candidate(db, series_request, job, url, None)
    assert again.id == download.id


async def test_source_failure_does_not_report_an_empty_success(db, series_request, monkeypatch):
    series_request.status = RequestStatus.APPROVED
    job = await service.queue_search(db, series_request, created_by=None)
    await db.commit()

    async def events(*args, **kwargs):
        yield {
            "kind": "complete",
            "candidates": [],
            "errors": [{"provider": "reelshort", "error": "HTTP 500"}],
        }

    monkeypatch.setattr(service, "engine_events", events)

    async def progress(*args):
        await db.commit()

    ctx = SimpleNamespace(job=job, session=db, progress=progress, cancelled=lambda: False)
    with pytest.raises(AppError):
        await service.handle_find_source(ctx)
    assert job.payload["acquisition"]["stage"] == "search_failed"


async def test_retry_keeps_search_preferences_and_rejects_superseded_jobs(
    db, admin_user, series_request
):
    from app.api.admin import retry_job

    series_request.status = RequestStatus.APPROVED
    job = await service.queue_search(
        db, series_request, created_by=admin_user.id, languages=["pt", "es"], review=False
    )
    job.status = JobStatus.FAILED
    job.error = "Navigation timeout"
    job.payload = {**job.payload, "searchErrors": [{"error": job.error}], "candidates": []}
    await db.commit()

    result = await retry_job(job.id, db, admin_user)
    assert result.status == JobStatus.QUEUED
    assert result.error is None
    assert result.payload["languages"] == ["pt", "es"]
    assert result.payload["reviewBeforeDownload"] is False
    assert result.payload["acquisition"] == {"stage": "searching"}
    assert "searchErrors" not in result.payload

    job.status = JobStatus.FAILED
    await db.flush()
    await service.queue_search(db, series_request, created_by=admin_user.id)
    await db.commit()
    with pytest.raises(AppError, match="newer acquisition"):
        await retry_job(job.id, db, admin_user)


async def test_cached_search_survives_failed_download_until_cleanup(db, admin_user, series_request):
    series_request.status = RequestStatus.APPROVED
    search = await service.queue_search(db, series_request, created_by=admin_user.id)
    search.status = JobStatus.SUCCEEDED
    url = "https://reelshort.dramafren.org/index.php?page=watch&id=abc&lang=es"
    search.payload = {**search.payload, "candidates": [{"url": url, "language": "es"}]}
    await db.commit()

    download = await service.confirm_candidate(db, series_request, search, url, admin_user.id)
    download.status = JobStatus.FAILED
    await db.commit()

    assert (await service.cached_search(db, series_request)).id == search.id
    assert (
        await service.queue_search(db, series_request, created_by=admin_user.id)
    ).id == search.id
    fresh = await service.queue_search(db, series_request, created_by=admin_user.id, refresh=True)
    assert fresh.id != search.id
    assert (await service.cached_search(db, series_request)).id == search.id
    await service.clear_cached_searches(db, series_request.id)
    await db.commit()
    assert await service.cached_search(db, series_request) is None
    assert "candidates" not in search.payload


# --- Catalogue-first resolution, search time limit, direct-page fallback -----------------------

import asyncio  # noqa: E402

import httpx  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.services import acquisition  # noqa: E402
from app.services.dramadex import StudioLink  # noqa: E402

REELSHORT_ID = "6a0f8432be29f7108105f4f8"


def _ctx(db, job):
    async def progress(*args):
        await db.commit()

    logs = []

    async def log(level, message):
        logs.append((str(level), message))

    return SimpleNamespace(
        job=job, session=db, progress=progress, log=log, cancelled=lambda: False, logs=logs
    )


async def _approved_search(db, row, *, source_url, review=True, poster_url=None, **extra):
    row.source_url = source_url
    row.poster_url = poster_url
    row.status = RequestStatus.APPROVED
    job = await service.queue_search(db, row, created_by=None, review=review)
    job.payload = {**job.payload, **extra}
    await db.commit()
    return job


def _forbid_discover(monkeypatch):
    calls = []

    async def events(ctx, operation, body, **kwargs):
        calls.append(operation)
        yield {"kind": "complete", "candidates": [], "errors": []}

    monkeypatch.setattr(service, "engine_events", events)
    return calls


async def test_reelshort_link_resolves_directly_without_searching(db, series_request, monkeypatch):
    calls = _forbid_discover(monkeypatch)
    job = await _approved_search(
        db, series_request, source_url=f"https://www.reelshort.com/movie/{REELSHORT_ID}"
    )
    await service.handle_find_source(_ctx(db, job))
    assert calls == ["discover"]  # ReelFren searched first, no match
    assert [c["url"] for c in job.payload["candidates"]] == [
        f"https://reelshort.dramafren.org/index.php?page=watch&id={REELSHORT_ID}&lang=es",
        f"https://reelshort.dramafren.org/index.php?page=watch&id={REELSHORT_ID}&lang=en",
    ]
    first = job.payload["candidates"][0]
    assert first["provider"] == "reelshort" and first["externalId"] == REELSHORT_ID
    assert first["idMatch"] and first["directFromCatalogue"]
    assert job.payload["acquisition"] == {
        "stage": "awaiting_review",
        "candidatesCount": 2,
        "resolution": "catalogue_direct",
    }
    assert not list(await db.scalars(select(Job).where(Job.type == JobType.DOWNLOAD_SERIES)))


async def test_direct_resolution_auto_downloads_spanish_with_english_fallback(
    db, series_request, monkeypatch
):
    calls = _forbid_discover(monkeypatch)
    job = await _approved_search(
        db,
        series_request,
        source_url=f"https://www.reelshort.com/movie/{REELSHORT_ID}",
        review=False,
    )
    await service.handle_find_source(_ctx(db, job))
    assert calls == ["discover"]  # ReelFren searched first, no match
    [download] = list(await db.scalars(select(Job).where(Job.type == JobType.DOWNLOAD_SERIES)))
    assert download.payload["language"] == "es"
    assert download.payload["url"].endswith("&lang=es")
    assert download.payload["directFromCatalogue"] is True
    assert download.payload["fallbackUrls"] == [
        f"https://reelshort.dramafren.org/index.php?page=watch&id={REELSHORT_ID}&lang=en"
    ]
    assert download.payload["languages"] == ["es", "en"]


async def test_dramadex_title_supplies_goodshort_numeric_id(db, series_request, monkeypatch):
    from app.services import dramadex

    calls = _forbid_discover(monkeypatch)
    asked = []

    class Client:
        async def title(self, title_id):
            asked.append(title_id)
            return SimpleNamespace(
                studios=(
                    StudioLink("imdb", "IMDb", "tt1234567", "https://www.imdb.com/title/tt1234567"),
                    StudioLink(
                        "goodshort",
                        "GoodShort",
                        "31000123456",
                        "https://www.goodshort.com/drama/the-dragon-king-31000123456",
                    ),
                )
            )

    async def try_client(session):
        return Client()

    monkeypatch.setattr(dramadex, "try_client", try_client)
    job = await _approved_search(
        db,
        series_request,
        source_url="https://www.goodshort.com/drama/the-dragon-king-31000123456",
        poster_url="/api/library/dramadex/titles/4321/poster",
    )
    await service.handle_find_source(_ctx(db, job))
    assert calls == ["discover"]  # ReelFren searched first, no match and asked == [4321]
    assert [c["url"] for c in job.payload["candidates"]] == [
        "https://goodshort.dramafren.org/index.php?page=watch&id=31000123456&lang=es",
        "https://goodshort.dramafren.org/index.php?page=watch&id=31000123456&lang=en",
    ]


def _search_client(monkeypatch, items):
    from app.services import dramadex

    asked = []

    class Client:
        async def search(self, query="", **kwargs):
            asked.append(query)
            return SimpleNamespace(items=items)

        async def title(self, title_id):  # pragma: no cover - must not be reached
            raise AssertionError("no title id is known")

    async def try_client(session):
        return Client()

    monkeypatch.setattr(dramadex, "try_client", try_client)
    return asked


GOODSHORT_URL = "https://www.goodshort.com/drama/the-dragon-king-31001055309"


async def test_goodshort_request_resolves_by_exact_dramadex_watch_url(db, viewer_user, monkeypatch):
    from app.schemas.requests import RequestCreateIn
    from app.services.requests import create

    calls = _forbid_discover(monkeypatch)
    asked = _search_client(
        monkeypatch,
        [
            # Same title, different show: its link differs, so it must never be chosen.
            SimpleNamespace(
                studios=(
                    StudioLink(
                        "goodshort",
                        "GoodShort",
                        "31009999999",
                        "https://www.goodshort.com/drama/the-dragon-king-31009999999",
                    ),
                )
            ),
            SimpleNamespace(
                studios=(StudioLink("goodshort", "GoodShort", "31001055309", GOODSHORT_URL + "/"),)
            ),
        ],
    )
    # A real request from the DramaDex picker: its poster proxy URL is refused on creation.
    out = await create(
        db,
        viewer_user,
        RequestCreateIn(
            title="The Dragon King",
            poster_url="/api/library/dramadex/titles/4321/poster",
            source_url=GOODSHORT_URL,
        ),
    )
    row = await db.get(SeriesRequest, out.id)
    assert row.poster_url is None
    job = await _approved_search(db, row, source_url=GOODSHORT_URL)
    await service.handle_find_source(_ctx(db, job))
    assert calls == ["discover"]  # ReelFren searched first, no match and asked == ["The Dragon King"]
    assert [c["url"] for c in job.payload["candidates"]] == [
        "https://goodshort.dramafren.org/index.php?page=watch&id=31001055309&lang=es",
        "https://goodshort.dramafren.org/index.php?page=watch&id=31001055309&lang=en",
    ]


async def test_dramadex_title_without_the_exact_watch_url_is_not_used(
    db, series_request, monkeypatch
):
    calls = _forbid_discover(monkeypatch)
    _search_client(
        monkeypatch,
        [
            SimpleNamespace(
                primary_title="The Dragon King",
                studios=(
                    StudioLink(
                        "goodshort",
                        "GoodShort",
                        "31009999999",
                        "https://www.goodshort.com/drama/the-dragon-king-31009999999",
                    ),
                ),
            )
        ],
    )
    job = await _approved_search(db, series_request, source_url=GOODSHORT_URL)
    await service.handle_find_source(_ctx(db, job))
    assert calls == ["discover", "discover"]  # ReelFren, then Dramafren fallback


def _title_client(monkeypatch, studios):
    from app.services import dramadex

    asked = []

    class Client:
        async def title(self, title_id):
            asked.append(title_id)
            return SimpleNamespace(studios=tuple(studios))

        async def search(self, query="", **kwargs):  # pragma: no cover - must not be reached
            raise AssertionError("the title id is known")

    async def try_client(session):
        return Client()

    monkeypatch.setattr(dramadex, "try_client", try_client)
    return asked


async def test_explicit_link_language_is_the_only_direct_candidate(db, series_request):
    series_request.source_url = f"https://www.reelshort.com/movie/{REELSHORT_ID}?lang=pt-BR"
    candidates = await acquisition.resolve_direct_candidates(db, series_request, ["es", "en"])
    assert [(c["language"], c["url"]) for c in candidates] == [
        (
            "pt-br",
            f"https://reelshort.dramafren.org/index.php?page=watch&id={REELSHORT_ID}&lang=pt-br",
        )
    ]


async def test_catalogue_title_uses_the_studio_whose_watch_url_is_the_request_link(
    db, series_request, monkeypatch
):
    asked = _title_client(
        monkeypatch,
        [
            # An older sibling of the same provider comes first; it is not the request's link.
            StudioLink(
                "goodshort",
                "GoodShort",
                "31000000001",
                "https://www.goodshort.com/drama/the-dragon-king-31000000001",
            ),
            StudioLink("goodshort", "GoodShort", "31001055309", GOODSHORT_URL),
        ],
    )
    series_request.source_url = GOODSHORT_URL
    series_request.poster_url = "/api/library/dramadex/titles/4321/poster"
    candidates = await acquisition.resolve_direct_candidates(db, series_request, ["es"])
    assert asked == [4321]
    assert [c["externalId"] for c in candidates] == ["31001055309"]


async def test_catalogue_title_without_the_request_link_is_not_used(
    db, series_request, monkeypatch
):
    _title_client(
        monkeypatch,
        [
            StudioLink("reelshort", "ReelShort", REELSHORT_ID, ""),
            StudioLink(
                "goodshort",
                "GoodShort",
                "31009999999",
                "https://www.goodshort.com/drama/the-dragon-king-31009999999",
            ),
        ],
    )
    series_request.source_url = GOODSHORT_URL
    series_request.poster_url = "/api/library/dramadex/titles/4321/poster"
    assert await acquisition._catalogue_edition(db, series_request) is None
    calls = _forbid_discover(monkeypatch)
    job = await _approved_search(
        db,
        series_request,
        source_url=GOODSHORT_URL,
        poster_url="/api/library/dramadex/titles/4321/poster",
    )
    await service.handle_find_source(_ctx(db, job))
    assert calls == ["discover", "discover"]  # ReelFren, then Dramafren fallback


async def test_catalogue_title_without_a_request_link_must_be_unambiguous(
    db, series_request, monkeypatch
):
    series_request.source_url = None
    series_request.external_ids = {"dramadex": "4321"}
    goodshort = StudioLink("goodshort", "GoodShort", "31001055309", "")
    _title_client(monkeypatch, [goodshort])
    assert await acquisition._catalogue_edition(db, series_request) == (
        "goodshort",
        "31001055309",
    )
    _title_client(monkeypatch, [goodshort, StudioLink("reelshort", "ReelShort", REELSHORT_ID, "")])
    assert await acquisition._catalogue_edition(db, series_request) is None


async def test_malformed_request_link_matches_nothing(db, series_request, monkeypatch):
    _search_client(
        monkeypatch,
        [
            SimpleNamespace(
                studios=(StudioLink("goodshort", "GoodShort", "31001055309", GOODSHORT_URL),)
            )
        ],
    )
    series_request.source_url = "https://www.goodshort.com:badport/drama/slug"
    assert await acquisition.resolve_direct_candidates(db, series_request, ["es", "en"]) == []
    assert not acquisition._same_url("https://[::1/x", GOODSHORT_URL)


async def test_dramadex_card_id_is_stored_on_the_request(db, viewer_user, monkeypatch):
    from app.schemas.requests import RequestCreateIn
    from app.services.dramadex import DramadexTitle
    from app.services.requests import _candidate_from, create

    card = _candidate_from(DramadexTitle(id=4321, primary_title="The Dragon King"))
    assert card.ids.dramadex_id == "4321"
    payload = RequestCreateIn.model_validate(
        {"title": card.title, "ids": card.ids.model_dump(by_alias=True)}
    )
    out = await create(db, viewer_user, payload)
    row = await db.get(SeriesRequest, out.id)
    assert row.external_ids == {"dramadex": "4321"}
    assert out.ids.dramadex_id == "4321"
    goodshort = StudioLink("goodshort", "GoodShort", "31001055309", "")
    asked = _title_client(monkeypatch, [goodshort])
    candidates = await acquisition.resolve_direct_candidates(db, row, ["es"])
    assert asked == [4321]
    assert [c["externalId"] for c in candidates] == ["31001055309"]


@pytest.mark.parametrize(
    "source_url,poster_url",
    [
        ("https://example.com/drama/reelygo/20742", None),
        ("https://www.goodshort.com/drama/the-dragon-king-31000123456", None),
        ("https://www.reelshort.com/movie/abc", None),
    ],
)
async def test_search_runs_when_no_direct_id_is_known(
    db, series_request, monkeypatch, source_url, poster_url
):
    calls = _forbid_discover(monkeypatch)
    job = await _approved_search(db, series_request, source_url=source_url, poster_url=poster_url)
    await service.handle_find_source(_ctx(db, job))
    assert calls == ["discover", "discover"]  # ReelFren, then Dramafren fallback
    assert "resolution" not in job.payload["acquisition"]


async def test_force_search_skips_direct_resolution(db, series_request, monkeypatch):
    calls = _forbid_discover(monkeypatch)
    job = await _approved_search(
        db,
        series_request,
        source_url=f"https://www.reelshort.com/movie/{REELSHORT_ID}",
        forceSearch=True,
    )
    await service.handle_find_source(_ctx(db, job))
    assert calls == ["discover", "discover"]  # ReelFren, then Dramafren fallback


async def test_confirming_a_direct_candidate_keeps_only_the_confirmed_language(db, series_request):
    job = await _approved_search(
        db,
        series_request,
        source_url=f"https://www.reelshort.com/movie/{REELSHORT_ID}",
        review=False,
    )
    candidates = await acquisition.resolve_direct_candidates(db, series_request, ["es", "en"])
    job.status = JobStatus.SUCCEEDED
    job.payload = {**job.payload, "candidates": candidates}
    await db.commit()
    download = await service.confirm_candidate(db, series_request, job, candidates[0]["url"], None)
    assert download.payload["language"] == "es"
    assert download.payload["directFromCatalogue"] is True
    assert download.payload["fallbackUrls"] == []
    # Even from an automatic search, a confirmed choice's follow-up search comes back for review.
    assert download.payload["reviewBeforeDownload"] is True


async def test_manual_spanish_confirmation_never_downloads_english(db, series_request, monkeypatch):
    monkeypatch.setattr(get_settings(), "downloader_key", "test-key")
    search = await _approved_search(
        db, series_request, source_url=f"https://www.reelshort.com/movie/{REELSHORT_ID}"
    )
    candidates = await acquisition.resolve_direct_candidates(db, series_request, ["es", "en"])
    search.status = JobStatus.SUCCEEDED
    search.payload = {**search.payload, "candidates": candidates}
    await db.commit()
    es = candidates[0]["url"]
    download = await service.confirm_candidate(db, series_request, search, es, None)
    await db.commit()
    tried = _script_engine(monkeypatch, [_engine_error("provider_http", 404)])
    with pytest.raises(AppError, match="HTTP 404"):
        await acquisition.handle_download_series(_ctx(db, download))
    assert tried == [es]
    assert download.payload["language"] == "es"
    [follow_up] = list(
        await db.scalars(select(Job).where(Job.type == JobType.FIND_SOURCE, Job.id != search.id))
    )
    assert follow_up.payload["forceSearch"] is True
    assert follow_up.payload["reviewBeforeDownload"] is True


async def test_refresh_runs_a_real_search_instead_of_the_catalogue_pages(
    db, series_request, monkeypatch
):
    calls = _forbid_discover(monkeypatch)
    series_request.source_url = f"https://www.reelshort.com/movie/{REELSHORT_ID}"
    series_request.status = RequestStatus.APPROVED
    job = await service.queue_search(db, series_request, created_by=None, refresh=True)
    await db.commit()
    assert job.payload["forceSearch"] is True
    await service.handle_find_source(_ctx(db, job))
    assert calls == ["discover", "discover"]  # ReelFren, then Dramafren fallback
    assert "resolution" not in job.payload["acquisition"]
    plain = await service.queue_search(db, series_request, created_by=None)
    assert plain is job or "forceSearch" not in plain.payload


def test_provider_edition_reads_reelfren_and_dramafren_accepts_its_namespace():
    assert acquisition.provider_edition("https://reelfren.net/drama/reelygo/20742") == (
        "reelygo",
        "20742",
    )
    assert acquisition.provider_edition("https://www.reelfren.net/drama/ReelShort/abc/") == (
        "reelshort",
        "abc",
    )
    assert acquisition.provider_edition("https://reelfren.net/about") is None
    assert acquisition.validate_source(
        "https://reelfren.dramafren.org/index.php?page=watch&id=20742"
    )
    assert {"dramabite", "flextv", "dramapops", "moboreels"} <= acquisition.PROVIDERS
    assert len(acquisition.PROVIDERS) == 20


async def test_timed_out_search_with_partial_candidates_awaits_review(
    db, series_request, monkeypatch
):
    seen = {}

    async def events(ctx, operation, body, overall_timeout=None):
        seen.update(body=body, timeout=overall_timeout)
        yield {
            "kind": "complete",
            "candidates": [
                {
                    "url": "https://reelshort.dramafren.org/index.php?page=watch&id=x&lang=es",
                    "language": "es",
                }
            ],
            "errors": [{"provider": "discovery", "error": "Search exceeded overall time limit"}],
            "timedOut": True,
        }

    monkeypatch.setattr(service, "engine_events", events)
    job = await _approved_search(db, series_request, source_url="https://example.com/drama/x/1")
    await service.handle_find_source(_ctx(db, job))
    assert seen["timeout"] == get_settings().discovery_timeout_seconds == 900
    assert seen["body"]["jobId"] == job.id
    assert job.payload["acquisition"] == {
        "stage": "awaiting_review",
        "candidatesCount": 1,
        "timedOut": True,
    }


async def test_timed_out_search_without_candidates_fails(db, series_request, monkeypatch):
    async def events(ctx, operation, body, overall_timeout=None):
        yield {"kind": "complete", "candidates": [], "errors": [], "timedOut": True}

    monkeypatch.setattr(service, "engine_events", events)
    job = await _approved_search(db, series_request, source_url="https://example.com/drama/x/1")
    with pytest.raises(AppError, match="search failed"):
        await service.handle_find_source(_ctx(db, job))
    assert job.payload["acquisition"]["stage"] == "search_failed"
    assert job.payload["acquisition"]["timedOut"] is True


async def test_overall_timeout_is_not_reset_by_keepalives(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "downloader_key", "test-key")

    async def keepalives():
        while True:
            await asyncio.sleep(0.02)
            yield b": keepalive\n\n"

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=keepalives()))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw))
    ctx = SimpleNamespace(cancelled=lambda: False)
    started = asyncio.get_running_loop().time()

    async def drain():
        async for _ in acquisition.engine_events(ctx, "discover", {}, overall_timeout=0.3):
            pass

    # The outer guard turns a regression (keepalives resetting the limit) into a failure, not
    # a hang: it fires as TimeoutError, which is not EngineTimeout.
    with pytest.raises(acquisition.EngineTimeout):
        await asyncio.wait_for(drain(), 5)
    assert asyncio.get_running_loop().time() - started < 2


async def test_overall_timeout_covers_a_stall_before_response_headers(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "downloader_key", "test-key")

    async def never_answers(request):
        await asyncio.sleep(30)
        return httpx.Response(200)  # pragma: no cover

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(never_answers)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw))
    ctx = SimpleNamespace(cancelled=lambda: False)
    started = asyncio.get_running_loop().time()

    async def drain():
        async for _ in acquisition.engine_events(ctx, "discover", {}, overall_timeout=0.2):
            pass

    with pytest.raises(acquisition.EngineTimeout):
        await asyncio.wait_for(drain(), 5)
    assert asyncio.get_running_loop().time() - started < 2


# --- DOWNLOAD_SERIES: direct page missing -> next language -> real search ---------------------


def _engine_error(reason, status=None):
    event = {"kind": "error", "phase": "extracting", "reason": reason}
    if status is not None:
        event["httpStatus"] = status
    return AppError(
        "REMOTE_IMPORT_FAILED", acquisition._engine_failure(event), 502, {"engineEvent": event}
    )


async def _direct_download(db, row):
    row.status = RequestStatus.APPROVED
    row.source_url = f"https://www.reelshort.com/movie/{REELSHORT_ID}"
    es, en = (
        f"https://reelshort.dramafren.org/index.php?page=watch&id={REELSHORT_ID}&lang={lang}"
        for lang in ("es", "en")
    )
    job = Job(
        type=JobType.DOWNLOAD_SERIES,
        payload={
            "requestId": row.id,
            "url": es,
            "language": "es",
            "provider": "reelshort",
            "directFromCatalogue": True,
            "fallbackUrls": [en],
            "languages": ["es", "en"],
            "reviewBeforeDownload": False,
        },
    )
    db.add(job)
    await db.commit()
    return job, es, en


def _script_engine(monkeypatch, outcomes):
    tried = []

    async def events(ctx, operation, body, **kwargs):
        tried.append(body["url"])
        outcome = outcomes[len(tried) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        yield outcome

    monkeypatch.setattr(acquisition, "engine_events", events)
    return tried


async def test_direct_download_falls_back_to_english_then_to_a_forced_search(
    db, series_request, monkeypatch
):
    monkeypatch.setattr(get_settings(), "downloader_key", "test-key")
    job, es, en = await _direct_download(db, series_request)
    tried = _script_engine(
        monkeypatch,
        [_engine_error("no_playable_episodes"), _engine_error("provider_http", 404)],
    )
    ctx = _ctx(db, job)
    with pytest.raises(AppError, match="HTTP 404"):
        await acquisition.handle_download_series(ctx)
    assert tried == [es, en]
    assert job.payload["url"] == en and job.payload["language"] == "en"
    [search] = list(await db.scalars(select(Job).where(Job.type == JobType.FIND_SOURCE)))
    assert search.payload["forceSearch"] is True
    assert search.payload["reviewBeforeDownload"] is False
    assert search.payload["requestId"] == series_request.id
    assert job.payload["fallbackSearchQueued"] is True
    assert job.payload["fallbackSearchJobId"] == search.id
    assert any("queued a Dramafren search" in message for _, message in ctx.logs)


async def test_direct_download_uses_english_when_spanish_page_is_missing(
    db, series_request, monkeypatch
):
    monkeypatch.setattr(get_settings(), "downloader_key", "test-key")
    job, es, en = await _direct_download(db, series_request)
    # The English page answers; a zero-episode completion stops right after the loop.
    tried = _script_engine(
        monkeypatch,
        [
            _engine_error("provider_http", 410),
            {"kind": "complete", "cleanTitle": "X", "downloadedCount": 0, "failedCount": 0},
        ],
    )
    with pytest.raises(AppError, match="Some episodes failed"):
        await acquisition.handle_download_series(_ctx(db, job))
    assert tried == [es, en]
    assert not list(await db.scalars(select(Job).where(Job.type == JobType.FIND_SOURCE)))


@pytest.mark.parametrize("reason", ["provider_access", "timeout"])
async def test_cloudflare_failure_is_not_read_as_a_missing_page(
    db, series_request, monkeypatch, reason
):
    monkeypatch.setattr(get_settings(), "downloader_key", "test-key")
    job, es, _ = await _direct_download(db, series_request)
    tried = _script_engine(monkeypatch, [_engine_error(reason)])
    with pytest.raises(AppError) as raised:
        await acquisition.handle_download_series(_ctx(db, job))
    assert tried == [es]
    assert raised.value.details["engineEvent"]["reason"] == reason
    assert not list(await db.scalars(select(Job).where(Job.type == JobType.FIND_SOURCE)))
    assert "fallbackSearchQueued" not in job.payload
