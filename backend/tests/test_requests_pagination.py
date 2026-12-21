"""The wishlist search pages: ten at a time, by relevance, with "load more" asking for the next.

What these pin is the part that fails silently: walking `offset` must neither repeat nor skip
a card, and the cast matches must keep their share on every page rather than only the first.
The fake indexer below answers like the real one — `?q=` in relevance order, `?person=` in
(updated_at, id) order that says nothing about relevance, `/people?q=` alphabetically, and
`/people/{id}` with the titles that person is credited on.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import requests as requests_api
from app.api.deps import get_current_user
from app.db import get_session
from app.errors import AppError, install_error_handlers
from app.services import dramadex
from app.services import requests as requests_service

pytestmark = pytest.mark.anyio


def brief(title_id: int, name: str) -> dict[str, Any]:
    """The list shape: no synopsis, like the real `GET /titles`."""
    return {"id": title_id, "primary_title": name, "year": 2025, "studios": []}


def detail(title_id: int, name: str) -> dict[str, Any]:
    return {**brief(title_id, name), "synopsis": f"{name}, in detail."}


class Indexer:
    """A fake DramaDex with a title ranking, a cast index and a roster."""

    def __init__(
        self,
        titles: list[tuple[int, str]],
        cast: list[tuple[int, str]] = (),  # type: ignore[assignment]
        people: list[dict[str, Any]] = (),  # type: ignore[assignment]
        fail_details: bool = False,
    ) -> None:
        self.titles = titles
        self.cast = list(cast)
        self.people = list(people)
        self.fail_details = fail_details
        self.names = {i: n for i, n in [*titles, *self.cast]}
        self.seen: list[httpx.Request] = []
        #: What is "down": any of "title" (`?q=`), "person" (`?person=`), "roster" (`/people`),
        #: or "all" (connection refused).
        self.down: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        path = urlsplit(str(request.url)).path.rstrip("/")
        asked = parse_qs(urlsplit(str(request.url)).query)
        if "all" in self.down:
            raise httpx.ConnectError("connection refused", request=request)
        if path.endswith("/people") and "roster" in self.down:
            return httpx.Response(500, json={"detail": "boom"})
        if path.endswith("/titles"):
            if ("person" in asked and "person" in self.down) or (
                "person" not in asked and "title" in self.down
            ):
                return httpx.Response(500, json={"detail": "boom"})
        if path.endswith("/people"):
            return httpx.Response(
                200, json=[{"id": p["id"], "name": p["name"]} for p in self.people]
            )
        if "/people/" in path:
            pid = int(path.rsplit("/", 1)[-1])
            person = next((p for p in self.people if p["id"] == pid), None)
            if person is None:
                return httpx.Response(404, json={"detail": "no such person"})
            return httpx.Response(
                200,
                json={
                    "id": pid,
                    "name": person["name"],
                    "titles": [brief(t, self.names.get(t, "?")) for t in person["titles"]],
                },
            )
        if path.endswith("/titles"):
            rows = self.cast if "person" in asked else self.titles
            limit = int(asked.get("limit", ["50"])[0])
            return httpx.Response(
                200, json={"items": [brief(i, n) for i, n in rows[:limit]], "next_cursor": None}
            )
        if "/titles/" in path:
            if self.fail_details:
                return httpx.Response(500, json={"detail": "boom"})
            tid = int(path.rsplit("/", 1)[-1])
            return httpx.Response(200, json=detail(tid, self.names.get(tid, "?")))
        return httpx.Response(404, json={"detail": "?"})

    def window_calls(self) -> list[str]:
        """The expensive part of a search: both rankings and the roster."""
        return [
            str(r.url)
            for r in self.seen
            if urlsplit(str(r.url)).path.rstrip("/").endswith(("/titles", "/people"))
        ]

    def people_detail_calls(self) -> list[int]:
        return [
            int(urlsplit(str(r.url)).path.rsplit("/", 1)[-1])
            for r in self.seen
            if "/people/" in urlsplit(str(r.url)).path
        ]

    def detail_calls(self) -> list[str]:
        return [
            urlsplit(str(r.url)).path
            for r in self.seen
            if "/titles/" in urlsplit(str(r.url)).path
        ]


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch) -> Callable[[Indexer], Indexer]:
    def install(indexer: Indexer) -> Indexer:
        class Fake(httpx.AsyncClient):
            def __init__(self, *a: Any, **kw: Any) -> None:
                kw["transport"] = httpx.MockTransport(indexer)
                super().__init__(*a, **kw)

        monkeypatch.setattr(dramadex.httpx, "AsyncClient", Fake)
        return indexer

    return install


async def a_member(db: AsyncSession, email: str):
    from app.models import User, UserRole
    from app.services.settings import SettingsService

    user = User(email=email, display_name="V", role=UserRole.VIEWER, locale="es")
    db.add(user)
    svc = SettingsService(db)
    await svc.set(dramadex.BASE_URL_SETTING, "http://dramadex.test:8099")
    await svc.set(dramadex.API_KEY_SETTING, "k")
    await db.commit()
    SettingsService.invalidate()
    return user


def titles(n: int, start: int = 1) -> list[tuple[int, str]]:
    # Ids deliberately NOT in rank order: the indexer's relevance order must survive as-is.
    return [(1000 - i, f"Title {i}") for i in range(start, start + n)]


async def walk(db: AsyncSession, user: Any, query: str, *, limit: int = 10) -> list[list[str]]:
    pages: list[list[str]] = []
    offset = 0
    for _ in range(40):
        page = await requests_service.search(db, user, query, limit=limit, offset=offset)
        pages.append([card.key for card in page.results])
        assert page.offset == offset
        assert page.limit == limit
        if not page.has_more:
            break
        offset += limit
    return pages


async def test_the_default_page_is_ten(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    serve(Indexer(titles(25)))
    user = await a_member(db, "pg1@example.com")

    page = await requests_service.search(db, user, "title")

    assert requests_service.DEFAULT_SEARCH_LIMIT == 10
    assert len(page.results) == 10
    assert page.has_more is True
    assert page.limit == 10 and page.offset == 0
    # In the indexer's relevance order, not by id.
    assert [c.title for c in page.results] == [f"Title {i}" for i in range(1, 11)]


async def test_offset_walks_every_result_once_in_relevance_order(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    serve(Indexer(titles(25)))
    user = await a_member(db, "pg2@example.com")

    pages = await walk(db, user, "title")

    assert [len(p) for p in pages] == [10, 10, 5]
    flat = [key for page in pages for key in page]
    assert len(flat) == len(set(flat)), "a card repeated across pages"
    assert flat == [f"dramadex:{i}" for i, _ in titles(25)]


async def test_has_more_is_false_on_an_exact_last_page(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    serve(Indexer(titles(20)))
    user = await a_member(db, "pg3@example.com")

    second = await requests_service.search(db, user, "title", offset=10)
    assert len(second.results) == 10
    assert second.has_more is False

    past = await requests_service.search(db, user, "title", offset=20)
    assert past.results == []
    assert past.has_more is False


async def test_the_same_page_comes_back_the_same_every_time(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    people = [
        {"id": 51, "name": "Adamson Lee", "titles": [702]},
        {"id": 52, "name": "Adam", "titles": [705]},
    ]
    serve(Indexer(titles(14), cast=[(701, "C1"), (702, "C2"), (705, "C5"), (703, "C3")],
                  people=people))
    user = await a_member(db, "pg4@example.com")

    assert await walk(db, user, "adam") == await walk(db, user, "adam")


async def test_cast_matches_keep_their_share_on_every_page(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    """Block by block: up to half of each page is reserved for cast matches, titles first."""
    cast = [(2000 + n, f"Cast {n}") for n in range(12)]
    serve(Indexer(titles(12), cast=cast))
    user = await a_member(db, "pg5@example.com")

    pages = await walk(db, user, "adam")
    flat = [key for page in pages for key in page]
    assert len(flat) == 24 and len(set(flat)) == 24

    cast_keys = {f"dramadex:{i}" for i, _ in cast}
    shares = [sum(key in cast_keys for key in page) for page in pages]
    assert shares == [5, 5, 2]
    # Titles first within each page.
    first = pages[0]
    assert first[:5] == [f"dramadex:{i}" for i, _ in titles(12)][:5]
    assert all(key in cast_keys for key in first[5:])


async def test_a_short_title_list_lets_cast_fill_the_page(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    cast = [(2000 + n, f"Cast {n}") for n in range(12)]
    serve(Indexer(titles(3), cast=cast))
    user = await a_member(db, "pg6@example.com")

    pages = await walk(db, user, "adam")
    assert [len(p) for p in pages] == [10, 5]
    assert pages[0][:3] == [f"dramadex:{i}" for i, _ in titles(3)]


async def test_cast_matches_are_ordered_by_how_well_the_name_matches(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    """`?person=` answers in (updated_at, id) order; the page must not."""
    people = [
        # Alphabetical, like `/people?q=`.
        {"id": 51, "name": "Adam", "titles": [705]},
        {"id": 52, "name": "Adam Daniel", "titles": [702]},
        {"id": 53, "name": "Lee Adams", "titles": [709]},
        {"id": 54, "name": "Madam Zhou", "titles": [703]},
    ]
    cast = [(709, "C9"), (703, "C3"), (702, "C2"), (705, "C5"), (701, "C1"), (700, "C0")]
    serve(Indexer([], cast=cast, people=people))
    user = await a_member(db, "pg7@example.com")

    page = await requests_service.search(db, user, "adam")

    # Exact name, name prefix, word prefix, anywhere, then unresolved by id.
    assert [c.key for c in page.results] == [
        "dramadex:705",
        "dramadex:702",
        "dramadex:709",
        "dramadex:703",
        "dramadex:700",
        "dramadex:701",
    ]
    assert all(c.matched_by_cast for c in page.results)


async def test_no_card_is_both_a_title_and_a_cast_match(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    """A show deep in the title ranking that the cast search also returns must appear once,
    in the same place, whichever page is asked for first."""
    ranking = titles(30)
    deep = ranking[25][0]
    cast = [(deep, ranking[25][1]), (2001, "Cast 1")]
    serve(Indexer(ranking, cast=cast))
    user = await a_member(db, "pg8@example.com")

    pages = await walk(db, user, "adam")
    flat = [key for page in pages for key in page]
    assert len(flat) == len(set(flat)) == 31
    assert flat.count(f"dramadex:{deep}") == 1


async def test_only_the_returned_page_is_fetched_in_detail(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    indexer = serve(Indexer(titles(40)))
    user = await a_member(db, "pg9@example.com")

    page = await requests_service.search(db, user, "title", offset=10)

    assert len(indexer.detail_calls()) == 10
    assert page.results[0].snippet == "Title 11, in detail."


async def test_a_failed_detail_still_returns_the_page(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    serve(Indexer(titles(12), fail_details=True))
    user = await a_member(db, "pg10@example.com")

    page = await requests_service.search(db, user, "title")
    assert len(page.results) == 10
    assert page.has_more is True


def test_interleave_reproduces_the_single_page_rule() -> None:
    """Block one is what the search returned before it paged."""
    titled = list(range(100, 120))
    credited = list(range(900, 906))
    merged = requests_service._interleave(titled, credited, 12)
    assert merged[:12] == [*titled[:6], *credited]
    assert merged[12:] == titled[6:]


# --- The route --------------------------------------------------------------------------------


def app_for(db: AsyncSession, user: Any) -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(requests_api.router, prefix="/api")

    async def session():
        yield db

    app.dependency_overrides[get_session] = session
    app.dependency_overrides[get_current_user] = lambda: user
    return app


async def test_the_route_pages_and_speaks_camel_case(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    serve(Indexer(titles(15)))
    user = await a_member(db, "pg11@example.com")

    async with AsyncClient(
        transport=ASGITransport(app=app_for(db, user)), base_url="http://test"
    ) as client:
        first = (await client.get("/api/requests/search", params={"q": "title"})).json()
        second = (
            await client.get("/api/requests/search", params={"q": "title", "offset": 10})
        ).json()

    assert len(first["results"]) == 10
    assert first["hasMore"] is True and first["offset"] == 0 and first["limit"] == 10
    assert len(second["results"]) == 5
    assert second["hasMore"] is False and second["offset"] == 10
    keys = [r["key"] for r in first["results"]] + [r["key"] for r in second["results"]]
    assert len(keys) == len(set(keys)) == 15


@pytest.mark.parametrize("offset", ["-1", "1001", "nope"])
async def test_the_route_rejects_a_bad_offset(
    db: AsyncSession, serve: Callable[[Indexer], Indexer], offset: str
) -> None:
    serve(Indexer(titles(3)))
    user = await a_member(db, f"pg-off{offset}@example.com")

    async with AsyncClient(
        transport=ASGITransport(app=app_for(db, user)), base_url="http://test"
    ) as client:
        result = await client.get("/api/requests/search", params={"q": "x", "offset": offset})
    assert result.status_code == 422


# --- A later page when the indexer stops answering -------------------------------------------


@pytest.mark.parametrize("down", ["all", "title", "person"])
async def test_a_later_page_fails_loudly_when_a_ranking_is_missing(
    db: AsyncSession, serve: Callable[[Indexer], Indexer], down: str
) -> None:
    """An empty 200 would read as "that was the last page"; one missing ranking would cut the
    offset from a different list. Either way the continuation must be an error."""
    cast = [(2000 + n, f"Cast {n}") for n in range(12)]
    indexer = serve(Indexer(titles(30), cast=cast))
    user = await a_member(db, f"pg-down-{down}@example.com")

    first = await requests_service.search(db, user, "adam")
    assert first.has_more is True

    requests_service.clear_search_cache()  # the window expired
    indexer.down = {down}
    with pytest.raises(AppError) as raised:
        await requests_service.search(db, user, "adam", offset=10)
    assert raised.value.code == "DRAMADEX_UNREACHABLE"
    assert raised.value.status_code == 502


async def test_the_route_answers_502_for_a_lost_continuation(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    indexer = serve(Indexer(titles(15)))
    user = await a_member(db, "pg-down-route@example.com")
    indexer.down = {"all"}

    async with AsyncClient(
        transport=ASGITransport(app=app_for(db, user)), base_url="http://test"
    ) as client:
        result = await client.get("/api/requests/search", params={"q": "title", "offset": 10})
    assert result.status_code == 502
    assert result.json()["error"]["code"] == "DRAMADEX_UNREACHABLE"


async def test_the_first_page_still_shows_whatever_answered(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    indexer = serve(Indexer(titles(5), cast=[(2001, "Cast 1")]))
    indexer.down = {"person"}
    user = await a_member(db, "pg-partial@example.com")

    page = await requests_service.search(db, user, "adam")
    assert [c.key for c in page.results] == [f"dramadex:{i}" for i, _ in titles(5)]
    assert page.providers == ["dramadex"]


async def test_the_first_page_with_the_indexer_down_is_still_the_silent_state(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    indexer = serve(Indexer(titles(5)))
    indexer.down = {"all"}
    user = await a_member(db, "pg-silent@example.com")

    page = await requests_service.search(db, user, "adam")
    assert page.results == [] and page.providers == [] and page.configured is True


# --- The window cache -------------------------------------------------------------------------


async def test_load_more_reuses_the_window(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    people = [{"id": 51, "name": "Adam", "titles": [2001]}]
    cast = [(2000 + n, f"Cast {n}") for n in range(12)]
    indexer = serve(Indexer(titles(30), cast=cast, people=people))
    user = await a_member(db, "pg-cache@example.com")

    first = await requests_service.search(db, user, "adam")
    asked = len(indexer.window_calls())
    roster = len(indexer.people_detail_calls())
    assert asked == 3  # ?q=, ?person=, /people

    # Spaced differently, same query: whitespace is collapsed before keying.
    second = await requests_service.search(db, user, "  adam ", offset=10)

    assert len(indexer.window_calls()) == asked
    assert len(indexer.people_detail_calls()) == roster
    keys = [c.key for c in first.results] + [c.key for c in second.results]
    assert len(keys) == len(set(keys)) == 20
    # And with the indexer gone, the cached window still serves the next page.
    indexer.down = {"all"}
    third = await requests_service.search(db, user, "adam", offset=20)
    assert len(third.results) == 10


async def test_a_failed_ranking_is_not_cached(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    indexer = serve(Indexer(titles(5), cast=[(2001, "Cast 1")]))
    user = await a_member(db, "pg-nocache@example.com")
    indexer.down = {"person"}
    degraded = await requests_service.search(db, user, "adam")
    assert "dramadex:2001" not in [c.key for c in degraded.results]

    indexer.down = set()
    healed = await requests_service.search(db, user, "adam")
    assert "dramadex:2001" in [c.key for c in healed.results]


async def test_the_window_expires(
    db: AsyncSession, serve: Callable[[Indexer], Indexer], monkeypatch: pytest.MonkeyPatch
) -> None:
    indexer = serve(Indexer(titles(5)))
    user = await a_member(db, "pg-ttl@example.com")
    now = [1000.0]
    monkeypatch.setattr(requests_service.time, "monotonic", lambda: now[0])

    await requests_service.search(db, user, "adam")
    asked = len(indexer.window_calls())
    now[0] += requests_service.WINDOW_TTL_SECONDS + 1
    await requests_service.search(db, user, "adam")
    assert len(indexer.window_calls()) == 2 * asked


def test_the_cache_is_bounded() -> None:
    window = requests_service._Window((), (), frozenset(), {}, complete=True, reached=True)
    for n in range(requests_service.WINDOW_CACHE_SIZE + 10):
        requests_service._store_window(("u", "k", str(n)), window)
    assert len(requests_service._windows) == requests_service.WINDOW_CACHE_SIZE
    assert ("u", "k", "0") not in requests_service._windows


# --- The roster is ranked here, not alphabetically -------------------------------------------


async def test_an_exact_name_is_not_crowded_out_by_the_alphabet(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    """`/people?q=` answers alphabetically. Ten "Adam A…" partial matches sort before "Adam";
    with a roster of five, his credit was never read and his show fell to the unresolved tier."""
    people = [
        {"id": 100 + n, "name": f"Aadam Partial {n:02d}", "titles": [3000 + n]} for n in range(10)
    ] + [{"id": 51, "name": "Adam", "titles": [2999]}]
    cast = [(3000 + n, f"C{n}") for n in range(10)] + [(2999, "His show")]
    indexer = serve(Indexer([], cast=cast, people=people))
    user = await a_member(db, "pg-roster@example.com")

    page = await requests_service.search(db, user, "adam")

    assert page.results[0].key == "dramadex:2999"
    # The one whole-name match is named, on his own show only.
    assert page.results[0].matched_person == "Adam"
    assert all(c.matched_person == "" for c in page.results[1:])
    assert all(c.matched_by_cast for c in page.results)
    # Bounded: the best five, not the whole roster of eleven.
    assert 51 in indexer.people_detail_calls()
    assert len(indexer.people_detail_calls()) == 5
    assert any("limit=50" in url for url in indexer.window_calls() if "/people" in url)


async def test_many_strong_matches_widen_the_lookups_up_to_a_cap(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    people = [{"id": 100 + n, "name": f"Adam {n:02d}", "titles": [3000 + n]} for n in range(12)]
    cast = [(3000 + n, f"C{n}") for n in range(12)]
    indexer = serve(Indexer([], cast=cast, people=people))
    user = await a_member(db, "pg-strong@example.com")

    page = await requests_service.search(db, user, "adam")

    assert len(indexer.people_detail_calls()) == requests_service._PEOPLE_DETAILS_STRONG
    assert all(c.matched_person == "" for c in page.results)


# --- A degraded page one never offers a continuation (A) ---------------------------------------


@pytest.mark.parametrize("down", ["person", "title", "roster"])
async def test_a_degraded_first_page_offers_no_more(
    db: AsyncSession, serve: Callable[[Indexer], Indexer], down: str
) -> None:
    """Page one built while a ranking or the roster failed is a different list from the one a
    recovered indexer would cut page two from. It must not offer "load more", and must not be
    stored for a later page to slice."""
    people = [{"id": 51, "name": "Adam", "titles": [2001]}]
    cast = [(2000 + n, f"Cast {n}") for n in range(15)]
    indexer = serve(Indexer(titles(30), cast=cast, people=people))
    user = await a_member(db, f"pg-degraded-{down}@example.com")
    indexer.down = {down}

    first = await requests_service.search(db, user, "adam")
    assert len(first.results) == 10
    assert first.has_more is False
    assert first.snapshot is None

    # Not cached: the next search asks the indexer again, and once healed it pages normally.
    asked = len(indexer.window_calls())
    indexer.down = set()
    healed = await requests_service.search(db, user, "adam")
    assert len(indexer.window_calls()) == asked + 3
    assert healed.has_more is True and healed.snapshot


# --- Snapshot binding (B) ----------------------------------------------------------------------


async def test_a_snapshot_continuation_slices_the_original_list(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    """The query cache expiring and the indexer re-ranking in between must not shift page two:
    with the snapshot it is cut from exactly the list page one was."""
    indexer = serve(Indexer(titles(30)))
    user = await a_member(db, "pg-snap@example.com")

    first = await requests_service.search(db, user, "adam")
    assert first.has_more and first.snapshot

    expected = await requests_service.search(
        db, user, "adam", offset=10, snapshot=first.snapshot
    )
    requests_service._windows.clear()  # the 60 s query cache expired...
    indexer.titles = list(reversed(indexer.titles))  # ...and a sync re-ranked everything
    asked = len(indexer.window_calls())

    second = await requests_service.search(db, user, "adam", offset=10, snapshot=first.snapshot)
    assert [c.key for c in second.results] == [c.key for c in expected.results]
    assert len(indexer.window_calls()) == asked  # nothing re-asked
    assert second.snapshot == first.snapshot
    keys = [c.key for c in first.results] + [c.key for c in second.results]
    assert len(set(keys)) == 20


async def test_page_one_from_the_query_cache_shares_its_snapshot(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    serve(Indexer(titles(30)))
    user = await a_member(db, "pg-snap-share@example.com")
    a = await requests_service.search(db, user, "adam")
    b = await requests_service.search(db, user, "adam")
    assert a.snapshot and a.snapshot == b.snapshot


async def test_an_expired_snapshot_is_refused_not_rebuilt(
    db: AsyncSession, serve: Callable[[Indexer], Indexer], monkeypatch: pytest.MonkeyPatch
) -> None:
    indexer = serve(Indexer(titles(30)))
    user = await a_member(db, "pg-snap-expired@example.com")
    now = [1000.0]
    monkeypatch.setattr(requests_service.time, "monotonic", lambda: now[0])

    first = await requests_service.search(db, user, "adam")
    assert first.snapshot
    now[0] += requests_service.SNAPSHOT_TTL_SECONDS + 1
    asked = len(indexer.window_calls())
    with pytest.raises(AppError) as raised:
        await requests_service.search(db, user, "adam", offset=10, snapshot=first.snapshot)
    assert raised.value.code == "REQUEST_SEARCH_EXPIRED"
    assert raised.value.status_code == 409
    assert len(indexer.window_calls()) == asked  # refused, not silently rebuilt


async def test_a_snapshot_stays_alive_while_it_is_used(
    db: AsyncSession, serve: Callable[[Indexer], Indexer], monkeypatch: pytest.MonkeyPatch
) -> None:
    serve(Indexer(titles(40)))
    user = await a_member(db, "pg-snap-sliding@example.com")
    now = [1000.0]
    monkeypatch.setattr(requests_service.time, "monotonic", lambda: now[0])

    first = await requests_service.search(db, user, "adam")
    step = requests_service.SNAPSHOT_TTL_SECONDS * 0.75
    now[0] += step
    await requests_service.search(db, user, "adam", offset=10, snapshot=first.snapshot)
    now[0] += step  # past the TTL from creation, within it from the last use
    third = await requests_service.search(db, user, "adam", offset=20, snapshot=first.snapshot)
    assert len(third.results) == 10


async def test_a_snapshot_from_another_query_or_an_unknown_one_is_refused(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    serve(Indexer(titles(30)))
    user = await a_member(db, "pg-snap-other@example.com")
    first = await requests_service.search(db, user, "adam")
    for query, snap in (("eve", first.snapshot), ("adam", "nonsense")):
        with pytest.raises(AppError) as raised:
            await requests_service.search(db, user, query, offset=10, snapshot=snap)
        assert raised.value.code == "REQUEST_SEARCH_EXPIRED"
    # The rightful owner can still use it.
    ok = await requests_service.search(db, user, "adam", offset=10, snapshot=first.snapshot)
    assert len(ok.results) == 10


def test_the_snapshot_store_is_bounded() -> None:
    for n in range(requests_service.SNAPSHOT_CACHE_SIZE + 10):
        window = requests_service._Window(
            (), (), frozenset(), {}, complete=True, reached=True, stable=True, snapshot=f"s{n}"
        )
        requests_service._store_snapshot(("u", "k", str(n)), window)
    assert len(requests_service._snapshots) == requests_service.SNAPSHOT_CACHE_SIZE
    assert "s0" not in requests_service._snapshots


async def test_the_route_carries_the_snapshot_and_answers_409_when_it_expired(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    serve(Indexer(titles(30)))
    user = await a_member(db, "pg-snap-route@example.com")
    async with AsyncClient(
        transport=ASGITransport(app=app_for(db, user)), base_url="http://test"
    ) as client:
        first = (await client.get("/api/requests/search", params={"q": "adam"})).json()
        assert first["hasMore"] is True and isinstance(first["snapshot"], str)
        second = await client.get(
            "/api/requests/search",
            params={"q": "adam", "offset": 10, "snapshot": first["snapshot"]},
        )
        assert second.status_code == 200 and len(second.json()["results"]) == 10

        requests_service.clear_search_cache()
        gone = await client.get(
            "/api/requests/search",
            params={"q": "adam", "offset": 10, "snapshot": first["snapshot"]},
        )
    assert gone.status_code == 409
    assert gone.json()["error"]["code"] == "REQUEST_SEARCH_EXPIRED"


# --- The cache key is the text sent upstream (D) ---------------------------------------------


async def test_the_cache_key_keeps_case_and_does_not_casefold(
    db: AsyncSession, serve: Callable[[Indexer], Indexer]
) -> None:
    """The catalogue matches with lower()/ILIKE, so "Straße" and "Strasse" are two different
    questions. `casefold()` made them one entry and served one's answer for the other."""
    indexer = serve(Indexer(titles(5)))
    user = await a_member(db, "pg-key@example.com")

    await requests_service.search(db, user, "Straße")
    asked = len(indexer.window_calls())
    await requests_service.search(db, user, "Strasse")
    assert len(indexer.window_calls()) == 2 * asked
    await requests_service.search(db, user, "STRASSE")
    assert len(indexer.window_calls()) == 3 * asked
    await requests_service.search(db, user, "  Straße  ")  # whitespace only: same entry
    assert len(indexer.window_calls()) == 3 * asked
