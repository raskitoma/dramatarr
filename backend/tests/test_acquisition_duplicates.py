"""A finished download answers everybody who asked for that title, not only one of them.

Several members can ask for the same drama; each gets a row of their own, tied together by
`dedupe_key`. The download is started from one of those rows. What this file pins down is the
audience of the outcome: every *open* row with that identity closes and is bound to the imported
series, a row an admin already answered keeps that answer, and nothing is matched by anything
weaker than an exact key or the exact URL that was downloaded.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models import (
    Job,
    JobStatus,
    JobType,
    RequestStatus,
    Series,
    SeriesRequest,
    User,
    UserRole,
)
from app.services import requests as request_service
from app.services.acquisition import (
    _answers_language,
    _language_tag,
    explicit_language,
    fulfil_matching_requests,
    handle_download_series,
    provider_edition,
)
from app.workers.queue import JobCanceled

URL = "https://reelshort.dramafren.org/index.php?page=watch&id=abc&lang=es"


async def member(db: Any, name: str) -> User:
    user = User(
        email=f"{name}@example.com",
        display_name=name,
        role=UserRole.VIEWER.value,
        locale="es",
    )
    db.add(user)
    await db.flush()
    return user


async def asked(db: Any, name: str, status: RequestStatus, **fields: Any) -> SeriesRequest:
    row = SeriesRequest(
        user_id=(await member(db, name)).id,
        title=fields.pop("title", "A Show"),
        dedupe_key=fields.pop("dedupe_key", "mydramalist:777"),
        status=status,
        **fields,
    )
    db.add(row)
    await db.flush()
    return row


@pytest.fixture
def announced(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []

    async def announce(session: Any, row: SeriesRequest) -> None:
        sent.append(row.id)

    monkeypatch.setattr(request_service, "_announce_ready", announce)
    return sent


@pytest.fixture
def engine(tmp_env: Any, monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """A download engine that completes one episode, and a probe that accepts it."""
    from app.services.scanner import scan as scanner
    from app.services.scanner.probe import ProbeOutcome, ProbeResult, VideoStream

    settings = get_settings()
    settings.downloader_key = "test-key"
    settings.download_staging_root = tmp_env / "incoming"

    async def fake_probe(*args: Any, **kwargs: Any) -> ProbeOutcome:
        return ProbeOutcome(
            result=ProbeResult(
                duration_seconds=72,
                container="mp4",
                video=[VideoStream(index=0, codec="h264", width=360, height=640)],
            )
        )

    monkeypatch.setattr(scanner, "probe", fake_probe)
    calls: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    async def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            text=(
                'data: {"kind":"complete","cleanTitle":"A Show",'
                '"downloadedCount":1,"failedCount":0}\n\n'
            ),
        )

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw)
    )
    return calls


async def run_download(db: Any, payload: dict[str, Any]) -> Job:
    job = Job(type=JobType.DOWNLOAD_SERIES, payload=payload)
    db.add(job)
    await db.commit()
    source = get_settings().download_staging_root / job.id / "A Show"
    source.mkdir(parents=True)
    (source / "Episode_01.mp4").write_bytes(b"completed media")

    async def record(*args: Any) -> None:
        return None

    ctx = SimpleNamespace(job=job, session=db, progress=record, log=record, cancelled=lambda: False)
    await handle_download_series(ctx)
    return job


async def reread(db: Any, row: SeriesRequest) -> SeriesRequest:
    found = await db.get(SeriesRequest, row.id, populate_existing=True)
    assert found is not None
    return found


async def test_every_open_duplicate_is_fulfilled_and_bound_to_the_series(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    earlier = datetime(2026, 1, 2, tzinfo=UTC)
    origin = await asked(db, "origin", RequestStatus.APPROVED)
    pending = await asked(db, "pending", RequestStatus.PENDING, seen_at=earlier)
    approved = await asked(db, "approved", RequestStatus.APPROVED)
    declined = await asked(db, "declined", RequestStatus.DECLINED, resolved_at=earlier)
    delivered = await asked(db, "delivered", RequestStatus.FULFILLED, resolved_at=earlier)
    # Same title, different identity: a title is not a key.
    unrelated = await asked(db, "unrelated", RequestStatus.PENDING, dedupe_key="mydramalist:778")

    job = await run_download(db, {"url": URL, "requestId": origin.id})

    series = await db.scalar(select(Series).where(Series.id == job.series_id))
    assert series is not None
    for row in (origin, pending, approved):
        row = await reread(db, row)
        assert row.status == RequestStatus.FULFILLED
        assert row.series_id == series.id
        assert row.resolved_at is not None and row.resolved_at != earlier
        # The in-app alert is re-armed: this is news to the requester.
        assert row.seen_at is None

    declined = await reread(db, declined)
    assert (declined.status, declined.series_id) == (RequestStatus.DECLINED, None)
    assert declined.resolved_at is not None
    assert declined.resolved_at.replace(tzinfo=UTC) == earlier
    delivered = await reread(db, delivered)
    assert (delivered.status, delivered.series_id) == (RequestStatus.FULFILLED, None)
    assert delivered.resolved_at is not None
    assert delivered.resolved_at.replace(tzinfo=UTC) == earlier
    unrelated = await reread(db, unrelated)
    assert (unrelated.status, unrelated.series_id) == (RequestStatus.PENDING, None)

    # One announcement per row that actually moved, and none for the ones that did not.
    assert sorted(announced) == sorted([origin.id, pending.id, approved.id])


async def test_a_manual_download_closes_only_requests_for_that_exact_url(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    same_url = await asked(
        db, "same", RequestStatus.PENDING, source_url=URL, dedupe_key="title:a show"
    )
    # Identical title and key, another language edition of it. Not the same thing.
    other_edition = await asked(
        db,
        "other",
        RequestStatus.PENDING,
        source_url=URL.replace("lang=es", "lang=pt"),
        dedupe_key="title:a show",
    )
    no_link = await asked(db, "bare", RequestStatus.APPROVED, dedupe_key="title:a show")

    job = await run_download(db, {"url": URL, "titleId": None})

    same_url = await reread(db, same_url)
    assert (same_url.status, same_url.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert (await reread(db, other_edition)).status == RequestStatus.PENDING
    assert (await reread(db, no_link)).status == RequestStatus.APPROVED
    assert announced == [same_url.id]


async def test_a_queued_download_for_an_already_fulfilled_duplicate_stops_before_the_transfer(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    done = await asked(db, "done", RequestStatus.FULFILLED)

    with pytest.raises(JobCanceled):
        await run_download(db, {"url": URL, "requestId": done.id})

    assert engine == []
    assert announced == []
    assert list(await db.scalars(select(Series))) == []


async def test_fulfilling_again_moves_nothing_and_announces_nobody(
    db: Any, tmp_env: Any, sample_series: Any, announced: list[str]
) -> None:
    """The transition is what notifies. A second pass over settled rows is silent."""
    series, _ = sample_series
    series_id = series.id
    origin = await asked(db, "origin", RequestStatus.FULFILLED)
    waiting = await asked(db, "waiting", RequestStatus.PENDING)
    waiting_id = waiting.id
    await db.commit()

    first = await fulfil_matching_requests(
        db, series_id=series_id, url=URL, origin=origin, resolved_by=None
    )
    second = await fulfil_matching_requests(
        db, series_id=series_id, url=URL, origin=origin, resolved_by=None
    )

    assert first == [waiting_id]
    assert second == []
    assert announced == [waiting_id]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (URL, "es"),
        ("https://reelshort.dramafren.org/watch?id=1&lang=pt-BR", "pt-br"),
        ("https://reelshort.dramafren.org/watch?id=1&LANG=PT_br", "pt-br"),
        ("https://reelshort.dramafren.org/watch?id=1&lang=es_419", "es-419"),
        # A malformed tail is dropped; the language it follows was still said.
        ("https://reelshort.dramafren.org/watch?id=1&lang=es-", "es"),
        ("https://reelshort.dramafren.org/watch?id=1&lang=es-!!", "es"),
        ("https://reelshort.dramafren.org/watch?id=1&language=EN", "en"),
        ("https://reelshort.dramafren.org/watch?id=1&lang=&language=fil", "fil"),
        ("https://reelshort.dramafren.org/watch?id=1&lang=es&language=pt", "es"),
        # Nothing explicit is nothing: not the path, not the host, not a lookalike parameter.
        ("https://reelshort.dramafren.org/es/watch?id=1", None),
        ("https://reelshort.dramafren.org/watch?id=1&slang=pt", None),
        ("https://reelshort.dramafren.org/watch?id=1&lang=", None),
        ("https://reelshort.dramafren.org/watch?id=1&lang=12", None),
        ("https://reelshort.dramafren.org/watch?id=1&lang=spanish", None),
        ("https://[broken/watch?lang=es", None),
        ("", None),
        (None, None),
    ],
)
def test_explicit_language_reads_only_what_the_url_states(
    url: str | None, expected: str | None
) -> None:
    assert explicit_language(url) == expected


async def test_a_shared_key_does_not_cross_an_explicit_language_edition(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    origin = await asked(db, "origin", RequestStatus.APPROVED, source_url=URL)
    portuguese = await asked(
        db, "pt", RequestStatus.APPROVED, source_url=URL.replace("lang=es", "lang=pt")
    )
    brazilian = await asked(
        db, "ptbr", RequestStatus.PENDING, source_url=URL.replace("lang=es", "language=pt-BR")
    )
    regional = await asked(
        db, "es419", RequestStatus.PENDING, source_url=URL.replace("lang=es", "lang=ES-419")
    )
    same = await asked(db, "same", RequestStatus.PENDING, source_url=URL)
    unstated = await asked(
        db, "unstated", RequestStatus.PENDING, source_url=URL.replace("&lang=es", "")
    )
    bare = await asked(db, "bare", RequestStatus.PENDING)

    job = await run_download(db, {"url": URL, "requestId": origin.id})

    for row in (portuguese, brazilian):
        row = await reread(db, row)
        assert (row.series_id, row.resolved_at) == (None, None)
    assert (await reread(db, portuguese)).status == RequestStatus.APPROVED
    assert (await reread(db, brazilian)).status == RequestStatus.PENDING
    closed = (origin, regional, same, unstated, bare)
    for row in closed:
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert sorted(announced) == sorted(row.id for row in closed)


@pytest.mark.parametrize(
    ("wanted", "downloaded", "closes"),
    [
        # Two regions of one language are two editions.
        ("es-ES", "es-419", False),
        ("es-419", "es-ES", False),
        ("pt-BR", "pt-PT", False),
        # A bare language on either side agrees with any region of it.
        ("es", "es-419", True),
        ("pt-BR", "pt", True),
        # The same tag, however it was written.
        ("es-419", "es_419", True),
        ("ES_419", "es-419", True),
        # A different language never agrees, with or without a region.
        ("pt-BR", "es-419", False),
        ("pt", "es-419", False),
    ],
)
async def test_regional_variants_only_match_their_own_region(
    db: Any,
    engine: list[httpx.Request],
    announced: list[str],
    wanted: str,
    downloaded: str,
    closes: bool,
) -> None:
    bare_url = URL.replace("&lang=es", "")
    download_url = f"{bare_url}&lang={downloaded}"
    origin = await asked(db, "origin", RequestStatus.APPROVED, source_url=download_url)
    duplicate = await asked(
        db, "duplicate", RequestStatus.PENDING, source_url=f"{bare_url}&lang={wanted}"
    )

    job = await run_download(db, {"url": download_url, "requestId": origin.id})

    duplicate = await reread(db, duplicate)
    if closes:
        assert (duplicate.status, duplicate.series_id) == (RequestStatus.FULFILLED, job.series_id)
    else:
        assert (duplicate.status, duplicate.series_id) == (RequestStatus.PENDING, None)


async def test_a_regional_payload_language_does_not_close_another_region(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    bare_url = URL.replace("&lang=es", "")
    origin = await asked(db, "origin", RequestStatus.APPROVED, source_url=bare_url)
    spain = await asked(db, "spain", RequestStatus.PENDING, source_url=bare_url + "&lang=es-ES")
    latam = await asked(db, "latam", RequestStatus.PENDING, source_url=bare_url + "&lang=es_419")
    plain = await asked(db, "plain", RequestStatus.PENDING, source_url=bare_url + "&lang=es")

    job = await run_download(db, {"url": bare_url, "requestId": origin.id, "language": "es-419"})

    assert (await reread(db, spain)).status == RequestStatus.PENDING
    for row in (latam, plain):
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.FULFILLED, job.series_id)


async def test_a_download_of_unknown_language_leaves_language_specific_duplicates_open(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    bare_url = URL.replace("&lang=es", "")
    origin = await asked(db, "origin", RequestStatus.APPROVED, source_url=bare_url)
    portuguese = await asked(db, "pt", RequestStatus.PENDING, source_url=bare_url + "&lang=pt")
    unstated = await asked(db, "unstated", RequestStatus.PENDING, source_url=bare_url + "&ref=x")
    same = await asked(db, "same", RequestStatus.PENDING, source_url=bare_url)
    bare = await asked(db, "bare", RequestStatus.PENDING)

    # Neither the URL nor a usable payload value says what language arrived.
    job = await run_download(
        db, {"url": bare_url, "requestId": origin.id, "language": "spanish"}
    )

    portuguese = await reread(db, portuguese)
    assert (portuguese.status, portuguese.series_id) == (RequestStatus.PENDING, None)
    closed = (origin, unstated, same, bare)
    for row in closed:
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert sorted(announced) == sorted(row.id for row in closed)


async def test_a_title_key_does_not_cross_two_different_source_urls(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    key = "title:a show:2025"
    other_show = URL.replace("id=abc", "id=xyz")
    origin = await asked(db, "origin", RequestStatus.APPROVED, source_url=URL, dedupe_key=key)
    different = await asked(
        db, "different", RequestStatus.PENDING, source_url=other_show, dedupe_key=key
    )
    same = await asked(db, "same", RequestStatus.PENDING, source_url=URL, dedupe_key=key)
    bare = await asked(db, "bare", RequestStatus.APPROVED, dedupe_key=key)

    job = await run_download(db, {"url": URL, "requestId": origin.id})

    different = await reread(db, different)
    assert (different.status, different.series_id) == (RequestStatus.PENDING, None)
    closed = (origin, same, bare)
    for row in closed:
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert sorted(announced) == sorted(row.id for row in closed)


async def test_a_title_key_does_not_cross_a_conflicting_provider_id(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    """The origin has no URL to compare, but the download and the duplicate each name an id."""
    key = "title:a show:2025"
    origin = await asked(db, "origin", RequestStatus.APPROVED, dedupe_key=key)
    other_id = await asked(
        db,
        "otherid",
        RequestStatus.PENDING,
        source_url=URL.replace("id=abc", "id=xyz"),
        dedupe_key=key,
    )
    other_provider = await asked(
        db,
        "otherprovider",
        RequestStatus.PENDING,
        source_url=URL.replace("reelshort.", "dramabox."),
        dedupe_key=key,
    )
    # The platform's own page, naming another id outright.
    platform_other = await asked(
        db,
        "platformother",
        RequestStatus.PENDING,
        source_url="https://www.reelshort.com/episodes?bookId=xyz",
        dedupe_key=key,
    )
    platform_same = await asked(
        db,
        "platformsame",
        RequestStatus.PENDING,
        source_url="https://www.reelshort.com/episodes?book_id=abc",
        dedupe_key=key,
    )
    # Same provider and id, written another way: not a conflict.
    same_id = await asked(
        db, "sameid", RequestStatus.PENDING, source_url=URL + "&ref=share", dedupe_key=key
    )
    # No id can be read from a slug or from an unknown host, so the key still decides.
    slug = await asked(
        db,
        "slug",
        RequestStatus.PENDING,
        source_url="https://www.reelshort.com/movie/a-show-xyz",
        dedupe_key=key,
    )
    elsewhere = await asked(
        db,
        "elsewhere",
        RequestStatus.PENDING,
        source_url="https://example.com/watch?id=xyz",
        dedupe_key=key,
    )
    bare = await asked(db, "bare", RequestStatus.PENDING, dedupe_key=key)

    job = await run_download(db, {"url": URL, "requestId": origin.id})

    for row in (other_id, other_provider, platform_other):
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.PENDING, None)
    closed = (origin, platform_same, same_id, slug, elsewhere, bare)
    for row in closed:
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert sorted(announced) == sorted(row.id for row in closed)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (URL, ("reelshort", "abc")),
        ("https://dramabox.dramafren.org/watch?bookId=42", ("dramabox", "42")),
        ("https://www.reelshort.com/episodes?book_id=9", ("reelshort", "9")),
        ("https://REELSHORT.com/x?id=%20abc%20", ("reelshort", "abc")),
        # The same hosts `sourceProvider` in downloader/src/discovery.js recognizes.
        ("https://mydramawave.com/watch?id=7", ("dramawave", "7")),
        ("https://www.mydramawave.com/watch?id=7", ("dramawave", "7")),
        ("https://m.MyDramaWave.com/watch?id=7", ("dramawave", "7")),
        ("https://dramawave.com/watch?id=7", ("dramawave", "7")),
        ("https://dramawave.dramafren.org/watch?id=7", ("dramawave", "7")),
        ("https://m.reelshort.com/episodes?id=9", ("reelshort", "9")),
        ("https://a.b.dramabox.com/x?bookId=42", ("dramabox", "42")),
        # A lookalike suffix is not a subdomain, and only `.com` platform hosts count.
        ("https://notmydramawave.com/watch?id=7", None),
        ("https://fakereelshort.com/watch?id=9", None),
        ("https://mydramawave.com.example.com/watch?id=7", None),
        ("https://www.reelshort.dramafren.org/watch?id=9", None),
        ("https://mydramawave.com/watch/slug-7", None),
        # The catalogue's canonical id-only watch pages, on the platform's own host.
        (
            "https://www.reelshort.com/movie/64596abc36c69c470e326454",
            ("reelshort", "64596abc36c69c470e326454"),
        ),
        (
            "https://reelshort.com/movie/64596ABC36C69C470E326454/?lang=es",
            ("reelshort", "64596abc36c69c470e326454"),
        ),
        ("https://www.dramabox.com/drama/41000116666", ("dramabox", "41000116666")),
        ("https://m.dramabox.com/drama/41000116666#top", ("dramabox", "41000116666")),
        (
            "https://netshort.com/full-episodes/1808387443220733954",
            ("netshort", "1808387443220733954"),
        ),
        (
            "https://netshort.com/es/full-episodes/1894647840766390274",
            ("netshort", "1894647840766390274"),
        ),
        # An explicit query id still speaks first.
        ("https://www.dramabox.com/drama/41000116666?bookId=42", ("dramabox", "42")),
        # Slugs, other prefixes, other providers' prefixes, deeper paths and mirrors: nothing.
        (
            "https://www.reelshort.com/movie/a-secret-heiress-64596abc36c69c470e326454",
            None,
        ),
        ("https://www.reelshort.com/movie/64596abc36c69c470e32645", None),
        ("https://www.reelshort.com/episodes/64596abc36c69c470e326454", None),
        ("https://www.reelshort.com/drama/41000116666", None),
        ("https://www.reelshort.com/es/movie/64596abc36c69c470e326454", None),
        ("https://www.dramabox.com/drama/41000116666/a-show", None),
        ("https://www.dramabox.com/drama/a-show-41000116666", None),
        ("https://www.dramabox.com/movie/64596abc36c69c470e326454", None),
        ("https://netshort.com/full-episodes/love-lights-1808387443220733954", None),
        ("https://netshort.com/drama/1983832035849748482", None),
        ("https://netshort.com/episode/1808055875428081665-ep-2", None),
        ("https://www.goodshort.com/drama/dragon-tamer-31001424670", None),
        ("https://www.goodshort.com/drama/31001424670", None),
        ("https://reelshort.dramafren.org/movie/64596abc36c69c470e326454", None),
        ("https://dramabox.dramafren.org/drama/41000116666", None),
        ("https://example.com/movie/64596abc36c69c470e326454", None),
        # A slug is not an id, a bare dramafren host names no provider, and nothing is guessed.
        ("https://www.reelshort.com/movie/a-show-abc", None),
        ("https://reelshort.dramafren.org/index.php?page=watch", None),
        ("https://dramafren.org/watch?id=abc", None),
        ("https://example.com/watch?id=abc", None),
        ("https://[broken/watch?id=abc", None),
        ("", None),
        (None, None),
    ],
)
def test_provider_edition_reads_only_a_known_host_and_an_explicit_id(
    url: str | None, expected: tuple[str, str] | None
) -> None:
    assert provider_edition(url) == expected


async def confirmed_download(db: Any, row: SeriesRequest, **payload: Any) -> Job:
    """The download an admin already confirmed for a request, still waiting in the queue."""
    job = Job(type=JobType.DOWNLOAD_SERIES, payload={"requestId": row.id, **payload})
    job.status = JobStatus.QUEUED
    db.add(job)
    await db.flush()
    return job


async def test_a_confirmed_download_keeps_its_own_language(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    """Nothing on these rows names a language; the download confirmed for each one does."""
    bare_url = URL.replace("&lang=es", "")
    origin = await asked(db, "origin", RequestStatus.APPROVED)
    by_url = await asked(db, "byurl", RequestStatus.APPROVED)
    await confirmed_download(db, by_url, url=bare_url + "&lang=pt", language="es")
    by_payload = await asked(db, "bypayload", RequestStatus.APPROVED)
    await confirmed_download(db, by_payload, url=bare_url, language="pt-BR")
    # The request's own link agreeing is not enough: its job's language must be answered too.
    own_link = await asked(db, "ownlink", RequestStatus.APPROVED, source_url=bare_url + "&lang=es")
    await confirmed_download(db, own_link, url=bare_url, language="pt")
    agrees = await asked(db, "agrees", RequestStatus.APPROVED)
    await confirmed_download(db, agrees, url=bare_url, language="es-419")
    unstated = await asked(db, "unstated", RequestStatus.APPROVED)
    await confirmed_download(db, unstated, url=bare_url)
    # A download that already ended says nothing about what is still wanted.
    finished = await asked(db, "finished", RequestStatus.APPROVED)
    for status in (JobStatus.FAILED, JobStatus.CANCELED):
        old = await confirmed_download(db, finished, url=bare_url, language="pt")
        old.status = status

    job = await run_download(db, {"url": URL, "requestId": origin.id})

    for row in (by_url, by_payload, own_link):
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.APPROVED, None)
    closed = (origin, agrees, unstated, finished)
    for row in closed:
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert sorted(announced) == sorted(row.id for row in closed)


async def test_a_generic_link_does_not_hide_the_confirmed_download_region(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    """Every language stated for a duplicate is checked, not just the first one found."""
    bare_url = URL.replace("&lang=es", "")
    generic = bare_url + "&lang=es"
    origin = await asked(db, "origin", RequestStatus.APPROVED)
    # A generic `es` link, but the download confirmed for it is Latin American Spanish.
    by_job_url = await asked(db, "byjoburl", RequestStatus.APPROVED, source_url=generic)
    await confirmed_download(db, by_job_url, url=bare_url + "&lang=es-419")
    by_payload = await asked(db, "bypayload", RequestStatus.APPROVED, source_url=generic)
    await confirmed_download(db, by_payload, url=bare_url, language="es-419")
    # The job's URL is generic too; only its payload names the region.
    payload_only = await asked(db, "payloadonly", RequestStatus.APPROVED, source_url=generic)
    await confirmed_download(db, payload_only, url=generic, language="es_419")
    # Confirmed for the very region being imported, and a generic one: both are answered.
    same_region = await asked(db, "sameregion", RequestStatus.APPROVED, source_url=generic)
    await confirmed_download(db, same_region, url=bare_url + "&lang=es-ES", language="es")
    all_generic = await asked(db, "allgeneric", RequestStatus.APPROVED, source_url=generic)
    await confirmed_download(db, all_generic, url=bare_url, language="es")

    job = await run_download(db, {"url": bare_url + "&lang=es-ES", "requestId": origin.id})

    for row in (by_job_url, by_payload, payload_only):
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.APPROVED, None)
    closed = (origin, same_region, all_generic)
    for row in closed:
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert sorted(announced) == sorted(row.id for row in closed)


async def test_the_newest_confirmed_download_is_the_one_that_speaks(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    bare_url = URL.replace("&lang=es", "")
    origin = await asked(db, "origin", RequestStatus.APPROVED)
    duplicate = await asked(db, "duplicate", RequestStatus.APPROVED)
    older = await confirmed_download(db, duplicate, url=bare_url, language="es")
    older.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    newer = await confirmed_download(db, duplicate, url=bare_url, language="pt")
    newer.created_at = datetime(2026, 1, 2, tzinfo=UTC)

    await run_download(db, {"url": URL, "requestId": origin.id})

    assert (await reread(db, duplicate)).status == RequestStatus.APPROVED


async def test_a_confirmed_download_for_another_edition_stays_open(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    origin = await asked(db, "origin", RequestStatus.APPROVED)
    other_id = await asked(db, "otherid", RequestStatus.APPROVED)
    await confirmed_download(db, other_id, url=URL.replace("id=abc", "id=xyz"))
    other_provider = await asked(db, "otherprovider", RequestStatus.APPROVED)
    await confirmed_download(db, other_provider, url=URL.replace("reelshort.", "dramabox."))
    # No id to read on the job's side, but it is another provider's host.
    other_host = await asked(db, "otherhost", RequestStatus.APPROVED)
    await confirmed_download(db, other_host, url="https://dramabox.dramafren.org/watch?lang=es")
    # Asked for with the very URL that was imported, then confirmed for something else.
    same_link = await asked(db, "samelink", RequestStatus.APPROVED, source_url=URL)
    await confirmed_download(db, same_link, url=URL.replace("id=abc", "id=xyz"))
    same_edition = await asked(db, "sameedition", RequestStatus.APPROVED)
    await confirmed_download(db, same_edition, url=URL + "&ref=share")
    identical = await asked(db, "identical", RequestStatus.APPROVED)
    await confirmed_download(db, identical, url=URL)

    job = await run_download(db, {"url": URL, "requestId": origin.id})

    for row in (other_id, other_provider, other_host, same_link):
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.APPROVED, None)
    closed = (origin, same_edition, identical)
    for row in closed:
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert sorted(announced) == sorted(row.id for row in closed)


async def test_a_confirmed_download_on_another_watch_path_stays_open(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    """Same host, two watch paths, no id to read: nothing shows they are one edition."""
    watch_a = "https://reelshort.dramafren.org/watch/a-show"
    watch_b = "https://reelshort.dramafren.org/watch/another-show"
    origin = await asked(db, "origin", RequestStatus.APPROVED)
    other_path = await asked(db, "otherpath", RequestStatus.APPROVED)
    await confirmed_download(db, other_path, url=watch_b)
    # The job names an id, but the imported URL does not: still not established.
    one_sided = await asked(db, "onesided", RequestStatus.APPROVED)
    await confirmed_download(db, one_sided, url=URL)
    # Asked for with the imported link itself, then confirmed for another path.
    same_link = await asked(db, "samelink", RequestStatus.APPROVED, source_url=watch_a)
    await confirmed_download(db, same_link, url=watch_b)
    identical = await asked(db, "identical", RequestStatus.APPROVED)
    await confirmed_download(db, identical, url=watch_a)
    no_job = await asked(db, "nojob", RequestStatus.APPROVED)

    job = await run_download(db, {"url": watch_a, "requestId": origin.id})

    for row in (other_path, one_sided, same_link):
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.APPROVED, None)
    closed = (origin, identical, no_job)
    for row in closed:
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert sorted(announced) == sorted(row.id for row in closed)


async def test_an_identical_url_does_not_override_the_confirmed_job_language(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    """The job's URL and the request's link are exactly the imported URL; its payload speaks."""
    origin = await asked(db, "origin", RequestStatus.APPROVED)
    other_language = await asked(db, "otherlanguage", RequestStatus.APPROVED, source_url=URL)
    await confirmed_download(db, other_language, url=URL, language="pt")
    other_region = await asked(db, "otherregion", RequestStatus.APPROVED)
    await confirmed_download(db, other_region, url=URL, language="pt-BR")
    agrees = await asked(db, "agrees", RequestStatus.APPROVED, source_url=URL)
    await confirmed_download(db, agrees, url=URL, language="es-419")
    unstated = await asked(db, "unstated", RequestStatus.APPROVED, source_url=URL)
    await confirmed_download(db, unstated, url=URL)

    job = await run_download(db, {"url": URL, "requestId": origin.id})

    for row in (other_language, other_region):
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.APPROVED, None)
    closed = (origin, agrees, unstated)
    for row in closed:
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert sorted(announced) == sorted(row.id for row in closed)


async def test_an_identical_url_of_unknown_language_leaves_a_language_job_open(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    bare_url = URL.replace("&lang=es", "")
    origin = await asked(db, "origin", RequestStatus.APPROVED)
    named = await asked(db, "named", RequestStatus.APPROVED, source_url=bare_url)
    await confirmed_download(db, named, url=bare_url, language="es")
    unstated = await asked(db, "unstated", RequestStatus.APPROVED, source_url=bare_url)
    await confirmed_download(db, unstated, url=bare_url)

    # No language on the imported URL and none in the importing job's payload.
    job = await run_download(db, {"url": bare_url, "requestId": origin.id})

    named = await reread(db, named)
    assert (named.status, named.series_id) == (RequestStatus.APPROVED, None)
    unstated = await reread(db, unstated)
    assert (unstated.status, unstated.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert sorted(announced) == sorted([origin.id, unstated.id])


async def test_the_originating_request_is_fulfilled_by_its_own_running_download(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    """The job that is importing is itself a running download for its request. Not a conflict."""
    origin = await asked(db, "origin", RequestStatus.APPROVED, source_url=URL + "&lang=pt")
    job = Job(
        type=JobType.DOWNLOAD_SERIES,
        payload={"url": URL, "requestId": origin.id, "language": "es"},
    )
    job.status = JobStatus.RUNNING
    db.add(job)
    await db.commit()
    source = get_settings().download_staging_root / job.id / "A Show"
    source.mkdir(parents=True)
    (source / "Episode_01.mp4").write_bytes(b"completed media")

    async def record(*args: Any) -> None:
        return None

    ctx = SimpleNamespace(job=job, session=db, progress=record, log=record, cancelled=lambda: False)
    await handle_download_series(ctx)

    origin = await reread(db, origin)
    assert (origin.status, origin.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert announced == [origin.id]


async def test_an_external_id_key_crosses_different_source_urls(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    """Unlike a title key, an external id is trusted across links that name no other edition."""
    origin = await asked(db, "origin", RequestStatus.APPROVED, source_url=URL)
    # No provider id can be read from either link, so nothing contradicts the key.
    slug = await asked(
        db,
        "slug",
        RequestStatus.PENDING,
        source_url="https://www.reelshort.com/movie/a-show-xyz",
    )
    elsewhere = await asked(
        db, "elsewhere", RequestStatus.PENDING, source_url="https://example.com/watch?id=xyz"
    )
    # The same provider and id, written another way.
    same_id = await asked(
        db,
        "sameid",
        RequestStatus.PENDING,
        source_url="https://www.reelshort.com/episodes?bookId=abc",
    )
    bare = await asked(db, "bare", RequestStatus.PENDING)

    job = await run_download(db, {"url": URL, "requestId": origin.id})

    closed = (origin, slug, elsewhere, same_id, bare)
    for row in closed:
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert sorted(announced) == sorted(row.id for row in closed)


@pytest.mark.parametrize("origin_url", [URL, None])
async def test_an_external_id_key_does_not_cross_a_conflicting_provider_id(
    db: Any, engine: list[httpx.Request], announced: list[str], origin_url: str | None
) -> None:
    """A shared external id still leaves open a row that asked for another provider edition."""
    origin = await asked(db, "origin", RequestStatus.APPROVED, source_url=origin_url)
    other_id = await asked(
        db, "otherid", RequestStatus.PENDING, source_url=URL.replace("id=abc", "id=xyz")
    )
    other_provider = await asked(
        db,
        "otherprovider",
        RequestStatus.PENDING,
        source_url=URL.replace("reelshort.", "dramabox."),
    )
    platform_other = await asked(
        db,
        "platformother",
        RequestStatus.PENDING,
        source_url="https://www.reelshort.com/episodes?bookId=xyz",
    )
    # The exact downloaded link is the same edition by the link itself.
    exact = await asked(db, "exact", RequestStatus.PENDING, source_url=URL)

    job = await run_download(db, {"url": URL, "requestId": origin.id})

    for row in (other_id, other_provider, platform_other):
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.PENDING, None)
    closed = (origin, exact)
    for row in closed:
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert sorted(announced) == sorted(row.id for row in closed)


async def test_the_payload_language_stands_in_when_the_downloaded_url_names_none(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    bare_url = URL.replace("&lang=es", "")
    origin = await asked(db, "origin", RequestStatus.APPROVED, source_url=bare_url)
    portuguese = await asked(db, "pt", RequestStatus.PENDING, source_url=bare_url + "&lang=pt")
    spanish = await asked(db, "es", RequestStatus.PENDING, source_url=bare_url + "&lang=es-MX")

    job = await run_download(db, {"url": bare_url, "requestId": origin.id, "language": "ES"})

    assert (await reread(db, portuguese)).status == RequestStatus.PENDING
    spanish = await reread(db, spanish)
    assert (spanish.status, spanish.series_id) == (RequestStatus.FULFILLED, job.series_id)


async def test_a_row_an_admin_changed_before_its_mail_is_not_announced(
    db: Any, tmp_env: Any, sample_series: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The batch commits, then the mails go out one by one. An answer given in between wins."""
    series, _ = sample_series
    series_id = series.id
    origin = await asked(db, "origin", RequestStatus.FULFILLED)
    first = await asked(db, "first", RequestStatus.PENDING)
    declined = await asked(db, "declined", RequestStatus.PENDING)
    reopened = await asked(db, "reopened", RequestStatus.PENDING)
    ids = [first.id, declined.id, reopened.id]
    await db.commit()
    sent: list[str] = []

    async def announce(session: Any, row: SeriesRequest) -> None:
        sent.append(row.id)
        if len(sent) == 1:
            # An admin acts while the first mail is on the wire.
            turned = await session.get(SeriesRequest, ids[1])
            turned.status = RequestStatus.DECLINED
            back = await session.get(SeriesRequest, ids[2])
            back.status = RequestStatus.PENDING
            back.series_id = None
            back.resolved_at = None
            await session.commit()

    monkeypatch.setattr(request_service, "_announce_ready", announce)

    moved = await fulfil_matching_requests(
        db, series_id=series_id, url=URL, origin=origin, resolved_by=None
    )

    assert moved == ids
    assert sent == [ids[0]]


async def test_a_canonical_watch_path_names_the_same_edition_as_the_provider_id(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    """`reelshort.com/movie/{id}` is read as that id, for and against the import."""
    book = "64596abc36c69c470e326454"
    imported = URL.replace("id=abc", f"id={book}")
    origin = await asked(db, "origin", RequestStatus.APPROVED)
    same = await asked(
        db, "same", RequestStatus.APPROVED, source_url=f"https://www.reelshort.com/movie/{book}"
    )
    other = await asked(
        db,
        "other",
        RequestStatus.APPROVED,
        source_url="https://www.reelshort.com/movie/69d91b3ee15105112e0dc022",
    )
    # Confirmed on the platform's canonical page for the very id being imported.
    confirmed = await asked(db, "confirmed", RequestStatus.APPROVED)
    await confirmed_download(db, confirmed, url=f"https://www.reelshort.com/movie/{book}")

    job = await run_download(db, {"url": imported, "requestId": origin.id})

    other = await reread(db, other)
    assert (other.status, other.series_id) == (RequestStatus.APPROVED, None)
    closed = (origin, same, confirmed)
    for row in closed:
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert sorted(announced) == sorted(row.id for row in closed)


async def searched_for(
    db: Any, row: SeriesRequest, status: JobStatus = JobStatus.SUCCEEDED, **payload: Any
) -> Job:
    """The source search queued when an admin approved a request, with the languages chosen."""
    job = Job(type=JobType.FIND_SOURCE, payload={"requestId": row.id, **payload})
    job.status = status
    db.add(job)
    await db.flush()
    return job


@pytest.mark.parametrize("status", [JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.SUCCEEDED])
async def test_the_languages_chosen_at_approval_keep_another_language_open(
    db: Any, engine: list[httpx.Request], announced: list[str], status: JobStatus
) -> None:
    origin = await asked(db, "origin", RequestStatus.APPROVED)
    others = await asked(db, "others", RequestStatus.APPROVED)
    await searched_for(db, others, status, languages=["pt", "en"])
    # Asked for with the imported link itself: the approval still chose other languages.
    same_link = await asked(db, "samelink", RequestStatus.APPROVED, source_url=URL)
    await searched_for(db, same_link, status, languages=["pt-BR"])
    other_region = await asked(db, "otherregion", RequestStatus.APPROVED)
    await searched_for(db, other_region, status, languages=["pt"])
    includes = await asked(db, "includes", RequestStatus.APPROVED)
    await searched_for(db, includes, status, languages=["pt", "ES"])
    region = await asked(db, "region", RequestStatus.APPROVED)
    await searched_for(db, region, status, languages=["es_419"])
    empty = await asked(db, "empty", RequestStatus.APPROVED)
    await searched_for(db, empty, status, languages=[])
    missing = await asked(db, "missing", RequestStatus.APPROVED)
    await searched_for(db, missing, status)
    malformed = await asked(db, "malformed", RequestStatus.APPROVED)
    await searched_for(db, malformed, status, languages="pt")
    no_search = await asked(db, "nosearch", RequestStatus.APPROVED)

    job = await run_download(db, {"url": URL, "requestId": origin.id})

    for row in (others, same_link, other_region):
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.APPROVED, None)
    closed = (origin, includes, region, empty, missing, malformed, no_search)
    for row in closed:
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert sorted(announced) == sorted(row.id for row in closed)


async def test_approved_languages_do_not_block_an_import_of_unknown_language(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    bare_url = URL.replace("&lang=es", "")
    origin = await asked(db, "origin", RequestStatus.APPROVED)
    duplicate = await asked(db, "duplicate", RequestStatus.APPROVED)
    await searched_for(db, duplicate, languages=["pt"])

    job = await run_download(db, {"url": bare_url, "requestId": origin.id})

    duplicate = await reread(db, duplicate)
    assert (duplicate.status, duplicate.series_id) == (RequestStatus.FULFILLED, job.series_id)


async def test_only_the_newest_live_search_and_no_confirmed_download_speaks(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    origin = await asked(db, "origin", RequestStatus.APPROVED)
    # An older search wanted Portuguese; the newest one includes Spanish.
    widened = await asked(db, "widened", RequestStatus.APPROVED)
    old = await searched_for(db, widened, languages=["pt"])
    old.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    new = await searched_for(db, widened, JobStatus.QUEUED, languages=["es"])
    new.created_at = datetime(2026, 1, 2, tzinfo=UTC)
    # The reverse: the newest search no longer includes Spanish.
    narrowed = await asked(db, "narrowed", RequestStatus.APPROVED)
    old = await searched_for(db, narrowed, languages=["es"])
    old.created_at = datetime(2026, 1, 1, tzinfo=UTC)
    new = await searched_for(db, narrowed, JobStatus.QUEUED, languages=["pt"])
    new.created_at = datetime(2026, 1, 2, tzinfo=UTC)
    # A search that failed or was canceled is not a standing choice.
    ended = await asked(db, "ended", RequestStatus.APPROVED)
    await searched_for(db, ended, JobStatus.FAILED, languages=["pt"])
    await searched_for(db, ended, JobStatus.CANCELED, languages=["pt"])
    # A confirmed download decides on its own; the search's list is not consulted.
    confirmed = await asked(db, "confirmed", RequestStatus.APPROVED)
    await searched_for(db, confirmed, languages=["pt"])
    await confirmed_download(db, confirmed, url=URL, language="es")
    # The import's language known only from its job payload still counts as known.
    job = await run_download(
        db, {"url": URL.replace("&lang=es", ""), "requestId": origin.id, "language": "es"}
    )

    narrowed = await reread(db, narrowed)
    assert (narrowed.status, narrowed.series_id) == (RequestStatus.APPROVED, None)
    closed = (origin, widened, ended, confirmed)
    for row in closed:
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert sorted(announced) == sorted(row.id for row in closed)


async def test_an_import_of_another_edition_than_the_origin_asked_for_does_not_close_its_key(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    """In review the admin confirmed a different show than the request linked."""
    asked_url = "https://www.reelshort.com/movie/" + "a" * 24
    imported = "https://reelshort.dramafren.org/index.php?page=watch&id=" + "b" * 24
    origin = await asked(db, "origin", RequestStatus.APPROVED, source_url=asked_url)
    # Same key as the origin: with and without a link of their own, neither is answered.
    no_link = await asked(db, "nolink", RequestStatus.APPROVED)
    same_ask = await asked(db, "sameask", RequestStatus.PENDING, source_url=asked_url)
    # Matched independently, by the exact imported link: closes whatever its key is.
    exact = await asked(db, "exact", RequestStatus.APPROVED, source_url=imported)
    exact_other_key = await asked(
        db, "exactkey", RequestStatus.PENDING, source_url=imported, dedupe_key="title:other"
    )
    # The exact link still answers to its own confirmed download's language.
    exact_pt = await asked(db, "exactpt", RequestStatus.APPROVED, source_url=imported)
    await confirmed_download(db, exact_pt, url=imported, language="pt")

    job = await run_download(db, {"url": imported, "requestId": origin.id, "language": "es"})

    for row in (no_link, same_ask, exact_pt):
        row = await reread(db, row)
        assert row.status in (RequestStatus.APPROVED, RequestStatus.PENDING)
        assert row.series_id is None
    closed = (exact, exact_other_key)
    for row in closed:
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.FULFILLED, job.series_id)
    assert set(announced) >= {row.id for row in closed}
    assert not set(announced) & {no_link.id, same_ask.id, exact_pt.id}


async def test_the_key_stands_when_the_origin_or_the_import_names_no_edition(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    # The origin's link has no readable id (a slug page), so nothing contradicts the import.
    origin = await asked(
        db,
        "origin",
        RequestStatus.APPROVED,
        source_url="https://www.goodshort.com/drama/a-show-31000123456",
    )
    duplicate = await asked(db, "duplicate", RequestStatus.APPROVED)
    # And the same edition named two ways is not a mismatch.
    job = await run_download(db, {"url": URL, "requestId": origin.id})

    duplicate = await reread(db, duplicate)
    assert (duplicate.status, duplicate.series_id) == (RequestStatus.FULFILLED, job.series_id)


async def test_the_same_edition_named_two_ways_still_closes_the_key(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    show = "c" * 24
    origin = await asked(
        db, "origin", RequestStatus.APPROVED, source_url=f"https://www.reelshort.com/movie/{show}"
    )
    duplicate = await asked(db, "duplicate", RequestStatus.APPROVED)

    job = await run_download(
        db,
        {
            "url": f"https://reelshort.dramafren.org/index.php?page=watch&id={show}",
            "requestId": origin.id,
        },
    )

    duplicate = await reread(db, duplicate)
    assert (duplicate.status, duplicate.series_id) == (RequestStatus.FULFILLED, job.series_id)


def test_und_is_an_unknown_language_not_a_language() -> None:
    for marker in ("und", "UND", "Und", " und ", "und-Latn", "UND_419"):
        assert _language_tag(marker) is None
    assert explicit_language(URL.replace("lang=es", "lang=und")) is None
    assert explicit_language(URL.replace("lang=es", "lang=UND")) is None
    # A later parameter that does name one still counts.
    assert explicit_language(URL.replace("lang=es", "lang=und&language=pt-BR")) == "pt-br"
    # Real three-letter and look-alike tags are untouched.
    assert _language_tag("fil") == "fil"
    assert _language_tag("un") == "un"
    assert not _answers_language("es", _language_tag("und"))


async def test_an_und_link_falls_back_to_the_payload_language(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    und_url = URL.replace("lang=es", "lang=und")
    origin = await asked(db, "origin", RequestStatus.APPROVED)
    spanish = await asked(
        db, "spanish", RequestStatus.APPROVED, source_url=URL.replace("id=abc", "id=abc&x=1")
    )

    job = await run_download(db, {"url": und_url, "requestId": origin.id, "language": "es"})

    spanish = await reread(db, spanish)
    assert (spanish.status, spanish.series_id) == (RequestStatus.FULFILLED, job.series_id)


async def test_an_und_download_behaves_as_one_of_unknown_language(
    db: Any, engine: list[httpx.Request], announced: list[str]
) -> None:
    und_url = URL.replace("lang=es", "lang=und")
    origin = await asked(db, "origin", RequestStatus.APPROVED)
    # Names no language: the key alone decides, and `und` must not read as a mismatch.
    plain = await asked(db, "plain", RequestStatus.APPROVED)
    # Approved for Portuguese: an unknown import changes nothing, so it closes.
    approved = await asked(db, "approved", RequestStatus.APPROVED)
    await searched_for(db, approved, languages=["pt"])
    # A duplicate whose own link says `und` names no language either.
    und_link = await asked(db, "undlink", RequestStatus.APPROVED, source_url=und_url)
    # A confirmed download whose payload says `und` states no language constraint.
    und_job = await asked(db, "undjob", RequestStatus.APPROVED)
    await confirmed_download(db, und_job, url=und_url, language="und")
    # Asked for Spanish outright: an unknown import does not answer it.
    spanish = await asked(db, "spanish", RequestStatus.APPROVED, source_url=URL)

    job = await run_download(db, {"url": und_url, "requestId": origin.id, "language": "UND"})

    spanish = await reread(db, spanish)
    assert (spanish.status, spanish.series_id) == (RequestStatus.APPROVED, None)
    for row in (plain, approved, und_link, und_job):
        row = await reread(db, row)
        assert (row.status, row.series_id) == (RequestStatus.FULFILLED, job.series_id)
