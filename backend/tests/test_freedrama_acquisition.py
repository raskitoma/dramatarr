"""FreeDrama (BlinkDrama, Melolo) routing: only for titles whose own source is freedrama.ai."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.errors import AppError
from app.models import Job, JobStatus, JobType, RequestStatus, SeriesRequest
from app.services import request_acquisition as service
from app.services.acquisition import (
    _engine_failure,
    engine_events,
    explicit_language,
    fulfil_matching_requests,
    provider_edition,
    source_route,
    validate_source,
)

SHOW = "https://freedrama.ai/en/show/guarded-by-a-queen-2-05e6410b"
CATALOGUE_URL = "https://freedrama.ai/en/show/show-05e6410b/1"


# --- validate_source --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        SHOW,
        f"{SHOW}/1",
        f"{SHOW}/76/",
        CATALOGUE_URL,
        "https://www.freedrama.ai/en/show/too-late-mafia-queen-c53b8e59",
        "https://freedrama.ai/pt-BR/show/a-b-05e6410b",
        "https://freedrama.ai:443/en/show/x-05e6410b",
    ],
)
def test_accepts_freedrama_show_pages(url):
    assert validate_source(url) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://freedrama.ai/en/show/x-05e6410b",
        "https://freedrama.ai/api/series/05e6410b",
        "https://freedrama.ai/media/series/x/index.m3u8",
        "https://freedrama.ai/u/someone",
        "https://freedrama.ai/c/someone",
        "https://freedrama.ai/en/categories/app/melolo",
        "https://freedrama.ai/show/x-05e6410b",
        f"{SHOW}?next=/api/",
        f"{SHOW}?",
        f"{SHOW}#1",
        f"{SHOW}/0",
        f"{SHOW}/1/extra",
        "https://freedrama.ai/en/show/x-05E6410B",
        "https://freedrama.ai/en/show/x-05e6410",
        "https://user:pw@freedrama.ai/en/show/x-05e6410b",
        "https://freedrama.ai:8443/en/show/x-05e6410b",
        "https://freedrama.ai.evil.example/en/show/x-05e6410b",
        "https://cdn.freedrama.ai/en/show/x-05e6410b",
    ],
)
def test_refuses_anything_else_on_freedrama(url):
    with pytest.raises(AppError):
        validate_source(url)


def test_dramafren_sources_are_unchanged():
    url = "https://reelshort.dramafren.org/index.php?page=watch&id=abc&lang=es"
    assert validate_source(url) == url
    with pytest.raises(AppError, match=r"dramafren\.org"):
        validate_source("https://www.reelshort.com/movie/abc")


# --- provider_edition / source_route ----------------------------------------------------------


def test_provider_edition_reads_the_freedrama_id8():
    assert provider_edition(SHOW) == ("freedrama", "05e6410b")
    assert provider_edition(f"{SHOW}/11") == ("freedrama", "05e6410b")
    # The slug is decoration: the catalogue's `show-{id8}` link is the same title.
    assert provider_edition(CATALOGUE_URL) == provider_edition(SHOW)
    assert provider_edition("https://freedrama.ai/en/show/other-c53b8e59") == (
        "freedrama",
        "c53b8e59",
    )
    assert provider_edition("https://freedrama.ai/api/series/05e6410b") is None
    assert provider_edition(f"{SHOW}?id=zzz") is None


def test_provider_edition_for_dramafren_platforms_is_unchanged():
    assert provider_edition("https://www.reelshort.com/movie/0123456789abcdef01234567") == (
        "reelshort",
        "0123456789abcdef01234567",
    )
    assert provider_edition("https://goodshort.dramafren.org/index.php?page=watch&id=42") == (
        "goodshort",
        "42",
    )
    assert provider_edition("https://www.dramabox.com/drama/41000012345") == (
        "dramabox",
        "41000012345",
    )


@pytest.mark.parametrize(
    "url,route",
    [
        (SHOW, "freedrama"),
        (CATALOGUE_URL, "freedrama"),
        ("https://www.reelshort.com/movie/abc", "dramafren"),
        ("https://www.dramabox.com/drama/41000012345", "dramafren"),
        ("https://www.goodshort.com/drama/x-123", "dramafren"),
        ("https://www.netshort.com/full-episodes/123456789012345678", "dramafren"),
        ("https://reelfren.net/drama/x", "dramafren"),
        ("https://freedrama.ai/api/x", "dramafren"),
        (None, "dramafren"),
    ],
)
def test_source_route(url, route):
    assert source_route(url) == route


# --- typed engine failures --------------------------------------------------------------------


def test_login_required_tells_the_operator_to_sign_in_with_google():
    message = _engine_failure(
        {"phase": "extracting", "reason": "login_required", "episode": 11, "route": "freedrama"}
    )
    assert message.startswith("Extraction (episode 11): ")
    assert "Google" in message
    assert "FreeDrama Chrome profile" in message
    assert "freedrama-login.sh" in message


def test_locked_and_unavailable_are_distinct():
    locked = _engine_failure({"phase": "extracting", "reason": "locked", "episode": 12})
    assert locked.startswith("Extraction (episode 12): ")
    assert "locked" in locked and "nothing was saved" in locked
    unavailable = _engine_failure({"phase": "downloading", "reason": "unavailable"})
    assert unavailable.startswith("Download: FreeDrama did not start playback")


@pytest.mark.parametrize("episode", ["11", 0, -1, 10**9, True, None, 1.5])
def test_untrusted_episode_values_are_not_echoed(episode):
    message = _engine_failure({"phase": "extracting", "reason": "locked", "episode": episode})
    assert message.startswith("Extraction: ")


def test_challenge_reads_as_provider_access():
    event = {"phase": "extracting", "reason": "provider_access", "code": "challenge"}
    assert _engine_failure(event) == (
        "Extraction: Provider access was blocked or its browser challenge did not finish"
    )


async def test_engine_error_event_raises_the_typed_message(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "downloader_key", "test-key")
    real_client = httpx.AsyncClient

    async def respond(request):
        return httpx.Response(
            200,
            text=(
                'data: {"kind":"error","phase":"extracting","reason":"login_required",'
                '"route":"freedrama","code":"login_required","episode":11}\n\n'
            ),
        )

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw)
    )
    ctx = SimpleNamespace(cancelled=lambda: False)
    with pytest.raises(AppError) as raised:
        async for _ in engine_events(ctx, "acquire", {"url": SHOW, "jobId": "a" * 32}):
            pass
    assert "episode 11" in raised.value.message
    assert "Google" in raised.value.message


# --- route selection --------------------------------------------------------------------------


async def _request(db, viewer_user, source_url):
    row = SeriesRequest(
        user_id=viewer_user.id,
        title="Guarded by a Queen",
        dedupe_key=f"test-{source_url}",
        source_url=source_url,
        status=RequestStatus.APPROVED,
    )
    db.add(row)
    await db.commit()
    return row


async def _run_search(db, row, monkeypatch, candidates, *, review=False):
    job = await service.queue_search(
        db, row, created_by=None, languages=["es", "en"], review=review
    )
    await db.commit()
    seen = {}

    async def events(ctx, operation, body, *, overall_timeout=None):
        assert overall_timeout == get_settings().discovery_timeout_seconds
        assert body.get("jobId") == job.id
        seen.update(operation=operation, body=body)
        yield {"kind": "complete", "candidates": candidates, "errors": []}

    monkeypatch.setattr(service, "engine_events", events)
    messages = []

    async def progress(percent, message):
        messages.append(message)
        await db.commit()

    ctx = SimpleNamespace(job=job, session=db, progress=progress, cancelled=lambda: False)
    await service.handle_find_source(ctx)
    downloads = list(await db.scalars(select(Job).where(Job.type == JobType.DOWNLOAD_SERIES)))
    return job, downloads, messages, seen


def _freedrama_candidate(url=SHOW, **extra):
    return {
        "title": "Guarded by a Queen",
        "url": url,
        "provider": "freedrama",
        "language": "en",
        "externalId": "05e6410b",
        "idMatch": True,
        "route": "freedrama",
        **extra,
    }


async def test_freedrama_request_routes_to_freedrama(db, viewer_user, monkeypatch):
    monkeypatch.setattr(get_settings(), "reelfren_primary_for_freedrama", False)
    row = await _request(db, viewer_user, CATALOGUE_URL)
    job, downloads, messages, seen = await _run_search(
        db, row, monkeypatch, [_freedrama_candidate()]
    )
    assert seen["operation"] == "discover"
    assert seen["body"]["sourceUrl"] == CATALOGUE_URL
    assert messages[0] == "Resolving FreeDrama source"
    assert job.payload["route"] == "freedrama"
    assert len(downloads) == 1
    assert downloads[0].payload["route"] == "freedrama"
    assert downloads[0].payload["url"] == SHOW
    assert downloads[0].payload["provider"] == "freedrama"


async def test_freedrama_request_never_takes_another_title_or_a_dramafren_result(
    db, viewer_user, monkeypatch
):
    monkeypatch.setattr(get_settings(), "reelfren_primary_for_freedrama", False)
    row = await _request(db, viewer_user, CATALOGUE_URL)
    job, downloads, _, _ = await _run_search(
        db,
        row,
        monkeypatch,
        [
            _freedrama_candidate("https://freedrama.ai/en/show/guarded-by-a-queen-e38d1423"),
            {
                "title": "Guarded by a Queen",
                "url": "https://reelshort.dramafren.org/index.php?page=watch&id=abc&lang=en",
                "provider": "reelshort",
                "language": "en",
                "idMatch": True,
            },
        ],
    )
    assert job.payload["candidates"] == []
    assert job.payload["acquisition"]["stage"] == "no_match"
    assert downloads == []


async def test_dramafren_request_keeps_the_dramafren_route(db, viewer_user, monkeypatch):
    row = await _request(db, viewer_user, "https://www.reelshort.com/movie/abc")
    url = "https://reelshort.dramafren.org/index.php?page=watch&id=abc&lang=es"
    job, downloads, messages, _ = await _run_search(
        db,
        row,
        monkeypatch,
        [{"title": "El Rey", "url": url, "provider": "reelshort", "language": "es", "idMatch": 1}],
    )
    # ReelFren search is primary by default; the Dramafren candidate it returns keeps its route.
    assert messages[0] == "Searching ReelFren"
    assert job.payload["route"] == "reelfren"
    assert [d.payload["route"] for d in downloads] == ["dramafren"]
    assert downloads[0].payload["url"] == url
    assert downloads[0].payload["provider"] == "reelshort"


async def test_review_then_confirm_records_the_freedrama_route(db, viewer_user, monkeypatch):
    row = await _request(db, viewer_user, CATALOGUE_URL)
    job, downloads, _, _ = await _run_search(
        db, row, monkeypatch, [_freedrama_candidate()], review=True
    )
    assert downloads == []
    assert job.payload["acquisition"]["stage"] == "awaiting_review"
    job.status = JobStatus.SUCCEEDED
    await db.commit()
    download = await service.confirm_candidate(db, row, job, SHOW, None)
    await db.commit()
    assert download.payload["route"] == "freedrama"
    assert download.payload["url"] == SHOW


async def test_confirming_a_dramafren_result_records_the_dramafren_route(db, viewer_user):
    row = await _request(db, viewer_user, "https://www.reelshort.com/movie/abc")
    job = await service.queue_search(db, row, created_by=None)
    job.status = JobStatus.SUCCEEDED
    url = "https://reelshort.dramafren.org/index.php?page=watch&id=abc&lang=pt"
    job.payload = {
        **job.payload,
        "candidates": [{"url": url, "language": "pt", "provider": "reelshort"}],
    }
    await db.commit()
    download = await service.confirm_candidate(db, row, job, url, None)
    assert download.payload["route"] == "dramafren"
    assert download.payload["language"] == "pt"


# --- language edition -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (SHOW, "en"),
        (f"{SHOW}/1", "en"),
        (CATALOGUE_URL, "en"),
        ("https://freedrama.ai/es/show/guardada-por-una-reina-05e6410b", "es"),
        ("https://www.freedrama.ai/es/show/x-05e6410b/3", "es"),
        ("https://freedrama.ai/pt-BR/show/a-b-05e6410b", "pt-br"),
        # Only the exact show shape is read; nothing else on or off the host is.
        ("https://freedrama.ai/en/categories/app/melolo", None),
        ("http://freedrama.ai/en/show/x-05e6410b", None),
        ("https://freedrama.ai.evil.example/es/show/x-05e6410b", None),
        ("https://reelshort.dramafren.org/es/watch?id=1", None),
    ],
)
def test_explicit_language_reads_the_freedrama_locale(url, expected):
    assert explicit_language(url) == expected


async def test_an_english_freedrama_import_does_not_fulfil_a_spanish_request(
    db, sample_series, monkeypatch
):
    from app.models import User, UserRole
    from app.services import requests as request_service

    announced = []

    async def announce(session, row):
        announced.append(row.id)

    monkeypatch.setattr(request_service, "_announce_ready", announce)

    async def asked(name, source_url, status=RequestStatus.PENDING):
        user = User(
            email=f"{name}@example.com", display_name=name, role=UserRole.VIEWER.value, locale="es"
        )
        db.add(user)
        await db.flush()
        row = SeriesRequest(
            user_id=user.id,
            title="Guarded by a Queen",
            dedupe_key="freedrama:05e6410b",
            source_url=source_url,
            status=status,
        )
        db.add(row)
        await db.flush()
        return row

    origin = await asked("origin", SHOW, RequestStatus.APPROVED)
    english = await asked("english", "https://freedrama.ai/en/show/show-05e6410b/1")
    spanish = await asked("spanish", "https://freedrama.ai/es/show/guardada-por-una-reina-05e6410b")
    await db.commit()

    series, _ = sample_series
    series_id = series.id
    moved = await fulfil_matching_requests(
        db, series_id=series_id, url=SHOW, origin=origin, resolved_by=None
    )

    assert set(moved) == {english.id}
    spanish = await db.get(SeriesRequest, spanish.id, populate_existing=True)
    assert (spanish.status, spanish.series_id) == (RequestStatus.PENDING, None)
    english = await db.get(SeriesRequest, english.id, populate_existing=True)
    assert english.status == RequestStatus.FULFILLED
