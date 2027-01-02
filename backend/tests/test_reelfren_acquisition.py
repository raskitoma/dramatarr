"""Tests for direct reelfren.net routing and FreeDrama -> ReelFren primary selection."""

from __future__ import annotations

from urllib.parse import urlsplit

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.errors import AppError
from app.models import Job, JobType, RequestStatus, SeriesRequest
from app.services import acquisition, request_acquisition
from app.workers.queue import JobContext


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://reelfren.net/drama/reelygo/20742", ("reelygo", "20742", None)),
        (
            "https://www.reelfren.net/drama/BlinkDrama/66408-he-left-me-at-the-altar?lang=en",
            ("blinkdrama", "66408", "en"),
        ),
        (
            "https://reelfren.net/watch/melolo/7611784446542351413-the-mafia?ep=11&lang=es",
            ("melolo", "7611784446542351413", "es"),
        ),
        ("http://reelfren.net/drama/reelygo/20742", None),
        ("https://reelfren.net/api/video?provider=reelygo&id=20742", None),
        ("https://reelfren.net/drama/onlyone", None),
        ("https://reelfren.net.evil.example/drama/reelygo/20742", None),
    ],
)
def test_reelfren_drama_url_parsing(url, expected):
    assert acquisition.reelfren_drama(url) == expected
    if expected is not None:
        assert acquisition.source_route(url) == acquisition.ROUTE_REELFREN
        assert acquisition.validate_source(url) == url
    elif urlsplit(url).hostname in {"reelfren.net", "www.reelfren.net"}:
        with pytest.raises(AppError):
            acquisition.validate_source(url)


async def test_reelfren_request_resolves_directly_to_reelfren_not_dramafren(db, viewer_user):
    row = SeriesRequest(
        user_id=viewer_user.id,
        dedupe_key="test-reelfren-20742",
        title="My Family Rip Out My S-Rank Spine, Now I'm SSS-Rank!",
        source_url="https://reelfren.net/drama/reelygo/20742",
        status=RequestStatus.APPROVED,
    )
    db.add(row)
    await db.commit()

    candidates = await acquisition.resolve_direct_candidates(db, row, ["es", "en"])
    assert len(candidates) == 2
    assert [c["url"] for c in candidates] == [
        "https://reelfren.net/drama/reelygo/20742?lang=es",
        "https://reelfren.net/drama/reelygo/20742?lang=en",
    ]
    assert all(c["route"] == acquisition.ROUTE_REELFREN for c in candidates)
    assert all("dramafren.org" not in c["url"] for c in candidates)


async def test_freedrama_request_uses_reelfren_primary_with_freedrama_fallback(
    db, viewer_user, monkeypatch
):
    row = SeriesRequest(
        user_id=viewer_user.id,
        dedupe_key="test-freedrama-66408",
        title="He Left Me at the Altar, I Married His Mafia Boss",
        source_url="https://freedrama.ai/en/show/he-left-me-at-the-altar-05e6410b",
        status=RequestStatus.APPROVED,
    )
    db.add(row)
    await db.commit()

    seen_calls = []

    async def fake_engine_events(ctx, kind, body, *, overall_timeout=None):
        seen_calls.append((kind, body))
        yield {
            "kind": "complete",
            "route": "reelfren",
            "candidates": [
                {
                    "title": row.title,
                    "url": "https://reelfren.net/drama/blinkdrama/66408?lang=en",
                    "provider": "blinkdrama",
                    "language": "en",
                    "externalId": "66408",
                    "episodes": 25,
                    "idMatch": False,
                    "titleMatch": True,
                    "route": "reelfren",
                }
            ],
            "errors": [],
        }

    monkeypatch.setattr(request_acquisition, "engine_events", fake_engine_events)
    settings = get_settings()
    monkeypatch.setattr(settings, "reelfren_primary_for_freedrama", True)

    job = await request_acquisition.queue_search(db, row, created_by=None, languages=["en"], review=True)
    await db.commit()

    ctx = JobContext(session=db, job=job)
    await request_acquisition.handle_find_source(ctx)

    assert len(seen_calls) == 1
    assert seen_calls[0][0] == "discover"
    assert seen_calls[0][1]["route"] == "reelfren"
    assert seen_calls[0][1]["providers"] == ["blinkdrama", "melolo"]

    urls = [c["url"] for c in job.payload["candidates"]]
    assert urls == [
        "https://reelfren.net/drama/blinkdrama/66408?lang=en",
        "https://freedrama.ai/en/show/he-left-me-at-the-altar-05e6410b",
    ]

    # Confirming the ReelFren candidate queues a download job with route == "reelfren"
    job.status = "succeeded"
    await db.commit()
    dl = await request_acquisition.confirm_candidate(
        db, row, job, "https://reelfren.net/drama/blinkdrama/66408?lang=en", created_by=None
    )
    assert dl.type == JobType.DOWNLOAD_SERIES
    assert dl.payload["route"] == acquisition.ROUTE_REELFREN
    assert dl.payload["title"] == row.title


async def test_freedrama_request_falls_back_to_freedrama_when_reelfren_times_out(
    db, viewer_user, monkeypatch
):
    row = SeriesRequest(
        user_id=viewer_user.id,
        dedupe_key="test-freedrama-timeout",
        title="Some BlinkDrama Title",
        source_url="https://freedrama.ai/en/show/some-title-05e6410b",
        status=RequestStatus.APPROVED,
    )
    db.add(row)
    await db.commit()

    async def timeout_events(ctx, kind, body, *, overall_timeout=None):
        raise acquisition.EngineTimeout(900)
        yield  # pragma: no cover

    monkeypatch.setattr(request_acquisition, "engine_events", timeout_events)
    settings = get_settings()
    monkeypatch.setattr(settings, "reelfren_primary_for_freedrama", True)

    job = await request_acquisition.queue_search(db, row, created_by=None, languages=["en"], review=True)
    await db.commit()

    ctx = JobContext(session=db, job=job)
    await request_acquisition.handle_find_source(ctx)

    assert len(job.payload["candidates"]) == 1
    assert job.payload["candidates"][0]["url"] == "https://freedrama.ai/en/show/some-title-05e6410b"
    assert job.payload["candidates"][0]["route"] == acquisition.ROUTE_FREEDRAMA


async def test_general_reelfren_discovery_primary_flag_falls_back_to_dramafren(
    db, viewer_user, monkeypatch
):
    row = SeriesRequest(
        user_id=viewer_user.id,
        dedupe_key="test-general-123",
        title="General Drama Title",
        source_url="https://example.com/drama/123",
        status=RequestStatus.APPROVED,
    )
    db.add(row)
    await db.commit()

    calls = []

    async def fake_events(ctx, kind, body, *, overall_timeout=None):
        calls.append(body.get("route"))
        if body.get("route") == "reelfren":
            yield {"kind": "complete", "candidates": [], "errors": []}
        else:
            yield {
                "kind": "complete",
                "candidates": [
                    {
                        "title": row.title,
                        "url": "https://dramabox.dramafren.org/index.php?page=watch&id=123&lang=en",
                        "provider": "dramabox",
                        "language": "en",
                        "externalId": "123",
                        "idMatch": False,
                        "titleMatch": True,
                    }
                ],
                "errors": [],
            }

    monkeypatch.setattr(request_acquisition, "engine_events", fake_events)
    settings = get_settings()
    monkeypatch.setattr(settings, "reelfren_discovery_primary", True)

    job = await request_acquisition.queue_search(db, row, created_by=None, languages=["en"], review=True)
    await db.commit()

    ctx = JobContext(session=db, job=job)
    await request_acquisition.handle_find_source(ctx)

    assert calls == ["reelfren", None]
    assert len(job.payload["candidates"]) == 1
    assert (urlsplit(job.payload["candidates"][0]["url"]).hostname or "").endswith(".dramafren.org")



async def test_freedrama_request_falls_back_to_freedrama_on_engine_app_error(
    db, viewer_user, monkeypatch
):
    row = SeriesRequest(
        user_id=viewer_user.id,
        dedupe_key="test-freedrama-apperror",
        title="Some Melolo Title",
        source_url="https://freedrama.ai/en/show/some-melolo-05e6410b",
        status=RequestStatus.APPROVED,
    )
    db.add(row)
    await db.commit()

    async def err_events(ctx, kind, body, *, overall_timeout=None):
        raise AppError("REMOTE_IMPORT_FAILED", "Chrome failed to launch", 502)
        yield  # pragma: no cover

    monkeypatch.setattr(request_acquisition, "engine_events", err_events)
    settings = get_settings()
    monkeypatch.setattr(settings, "reelfren_primary_for_freedrama", True)

    job = await request_acquisition.queue_search(db, row, created_by=None, languages=["en"], review=True)
    await db.commit()

    ctx = JobContext(session=db, job=job)
    await request_acquisition.handle_find_source(ctx)

    assert len(job.payload["candidates"]) == 1
    assert job.payload["candidates"][0]["url"] == "https://freedrama.ai/en/show/some-melolo-05e6410b"
    assert job.payload["candidates"][0]["route"] == acquisition.ROUTE_FREEDRAMA


def test_reelfren_is_the_default_primary_discovery_and_freedrama_source():
    fields = type(get_settings()).model_fields
    assert fields["reelfren_discovery_primary"].default is True
    assert fields["reelfren_primary_for_freedrama"].default is True
