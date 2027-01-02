"""The wishlist: searching for something to ask for, asking, and answering.

This module is the whole of the requests feature's logic, and it is bounded by one rule stated
once here rather than repeated at every function: **nothing in it fetches, downloads or
schedules anything.** A request is a note. The search below reads catalogues the app is already
configured to read — TMDB's API and the household's own SearXNG instance — so that the note
carries a title, a picture and a link instead of a half-remembered phrase; then it stops. The
admin reads the note and acts in the world.

Two things follow from that and are worth naming before the code:

*The search merges two sources that disagree about what a result is.* TMDB answers with
records: a title, a year, a poster, an id. SearXNG answers with pages: a URL, a headline, an
extract. Both are useful and neither is sufficient — TMDB routinely does not have the household's
short-form Asian drama at all, which is the reason `app.services.discovery` exists, and a bare
web link is a poor thing to put on a card. So TMDB's rows go first, web results that name a TMDB
id are promoted into records by looking that id up, and what is left stays a link with its
domain printed on it. A member choosing between five cards can always see which source each one
came from.

*Identity is a key, not a fuzzy match.* Every candidate and every stored row carries a
`dedupe_key` derived from the strongest identifier it has. That is what lets the search say "you
already asked for this" truthfully, what makes the unique constraint meaningful, and what lets
the admin see that three people asked for the same drama under three different spellings.
Falling back to a normalized title is the weakest tier and it is honest about being weak: two
unrelated shows with the same normalized name in the same year would collide, which in a
household of six people is a price worth paying for never showing the same card twice.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import AppError, Conflict, MailNotConfigured, NotFound
from app.models import RequestStatus, Series, SeriesRequest, SeriesTitle, User
from app.schemas.library import DiscoveredIds
from app.schemas.requests import (
    AdminSeriesRequestOut,
    RequestCandidate,
    RequestCounts,
    RequestCreateIn,
    RequestPatchIn,
    RequestRequester,
    RequestSearchResults,
    RequestSeriesRef,
    SeriesRequestOut,
)
from app.services import dramadex
from app.services.images import avatar_url, is_request_poster
from app.services.mail import send_mail
from app.services.search.normalize import normalize
from app.utils.time import utcnow

log = logging.getLogger(__name__)

#: The only host a request's `poster_url` may point at.
#:
#: A member's chosen poster is rendered in an `<img>` **in the admin's browser**, which makes
#: an arbitrary URL in that column a beacon: whoever controls it learns when an admin opened
#: the requests page and from which address. TMDB's image CDN is already loaded on every other
#: screen of this app, so allowing it adds no exposure that does not already exist, and
#: allowing nothing else keeps the column from becoming a way to point somebody else's browser
#: anywhere. A URL that fails this is dropped, not rejected — the request is the point, the
#: picture is decoration.
#: Posters now come from this application's own DramaDex proxy, never a third-party CDN, so
#: "is this URL safe to render" collapses to "is it one of ours". With TMDB gone there is no
#: external host on the allowlist at all, which is strictly the safer shape.
_POSTER_PREFIX = "/api/library/dramadex/titles/"

#: How many web results carrying a TMDB id are promoted into full records. Each promotion is
#: one TMDB request, made while a member waits, so this is a latency budget rather than a
#: completeness one — the rows past it still appear, as links.
_MAX_TMDB_ENRICH = 6

#: Upper bound on a member's own list. A household wishlist that reaches this has a different
#: problem than pagination would solve.
MAX_OWN_REQUESTS = 200

#: Ten per page, ordered by relevance, with "load more" asking for the next ten.
DEFAULT_SEARCH_LIMIT = 10
MAX_SEARCH_LIMIT = 30


# --- Identity ----------------------------------------------------------------------------------


def _clean_ids(ids: DiscoveredIds) -> dict[str, Any]:
    """The non-TMDB, non-IMDb identifiers, as the JSON blob the row stores.

    Empty keys are dropped rather than stored as null, so `external_ids` is either absent or
    meaningful and the admin UI can iterate it without filtering.
    """
    out: dict[str, Any] = {}
    if ids.mydramalist_id:
        out["mydramalist"] = ids.mydramalist_id
    if ids.dramaboxdb_id:
        out["dramaboxdb"] = ids.dramaboxdb_id
        if ids.dramaboxdb_slug:
            out["dramaboxdbSlug"] = ids.dramaboxdb_slug
    if ids.wikidata_id:
        out["wikidata"] = ids.wikidata_id
    if ids.wikipedia_title:
        out["wikipedia"] = ids.wikipedia_title
        if ids.wikipedia_lang:
            out["wikipediaLang"] = ids.wikipedia_lang
    # Client-echoed, so only a DramaDex id's own shape (digits) is stored.
    dramadex_id = (ids.dramadex_id or "").strip()
    if dramadex_id.isdigit():
        out["dramadex"] = dramadex_id
    return out


def dedupe_key(ids: DiscoveredIds, title: str, year: int | None = None) -> str:
    """The strongest identity this candidate has, as one comparable string.

    The tiers are ordered by how much they actually pin down a title. A TMDB id is the same
    show for everybody; a MyDramaList id is the same show for everybody who uses MyDramaList;
    a normalized title is a guess that is right almost always and cheap to be wrong about.
    Wikipedia sits below the drama databases deliberately — an article can cover a franchise
    rather than a season.
    """
    if ids.tmdb_id:
        # The kind is part of the key: `/movie/1396` and `/tv/1396` are different titles.
        return f"tmdb:{ids.tmdb_kind or 'tv'}:{ids.tmdb_id}"
    if ids.imdb_id:
        return f"imdb:{ids.imdb_id}"
    if ids.mydramalist_id:
        return f"mydramalist:{ids.mydramalist_id}"
    if ids.dramaboxdb_id:
        return f"dramaboxdb:{ids.dramaboxdb_id}"
    if ids.wikidata_id:
        return f"wikidata:{ids.wikidata_id}"
    if ids.wikipedia_title:
        return f"wikipedia:{ids.wikipedia_lang or ''}:{ids.wikipedia_title}"

    normalized = normalize(title) or (title or "").strip().lower()
    # The year joins the key only when there is one. Adding a placeholder would split "the
    # same title, asked for twice, once with a year" into two rows.
    return f"title:{normalized}:{year}" if year else f"title:{normalized}"


def _domain(url: str | None) -> str:
    """`https://www.themoviedb.org/tv/1396` → `themoviedb.org`. Derived, never accepted."""
    if not url:
        return ""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _is_http_url(value: str | None) -> bool:
    return bool(value) and str(value).startswith(("http://", "https://"))


def safe_poster_url(value: str | None) -> str | None:
    """The poster if it comes from somewhere this app vouches for, otherwise nothing.

    Exactly two sources qualify, and everything else is dropped:

    * TMDB's image CDN, which every other screen in the app already loads from, so allowing it
      adds no exposure that does not already exist.
    * A path this server serves itself (`/api/stream/images/requests/…`), written by
      `images.cache_request_poster` after the bytes went through the guarded fetch and were
      re-encoded by ffmpeg. Same-origin, so it also works for a member outside the house.

    Anything else would put a third party's URL in the *admin's* browser when they open the
    queue, which is a beacon: whoever controls it learns when the page was opened and from
    where. See `_POSTER_PREFIX`.
    """
    if is_request_poster(value):
        return str(value)
    if not _is_http_url(value):
        return None
    text = str(value or "")
    return text if text.startswith(_POSTER_PREFIX) else None


# --- Searching ---------------------------------------------------------------------------------


def _visible(sees_restricted: bool) -> list[Any]:
    """Restriction predicate, imported lazily to keep this module free of a library import cycle.

    For a member who may not see a restricted series, a match against one must read as **no
    match** — "we already have this" discloses the title just as plainly as listing it. The
    consequence is deliberate: they can file an ordinary request for something the household
    already holds, the admin sees it and declines. That is better than an error message quoting
    a hidden title back at them.
    """
    from app.services.library import restriction_conditions

    return list(restriction_conditions(sees_restricted=sees_restricted))


async def _mark_in_library(
    session: AsyncSession, candidates: Sequence[RequestCandidate], *, sees_restricted: bool
) -> None:
    """Flag the cards the household already owns.

    Two ways in, because the two sources identify things differently: a TMDB id matches
    `series.tmdb_id` exactly, and everything else is matched on the normalized title against
    `series_titles`, which is the same index the library's own multilingual search uses — so a
    show filed under its Korean title is still recognized when somebody asks for it in
    romanization.
    """
    if not candidates:
        return

    tmdb_ids = {int(c.ids.tmdb_id) for c in candidates if c.ids.tmdb_id}
    normalized = {n: c.title for c in candidates if (n := normalize(c.title))}

    by_tmdb: dict[int, tuple[str, str]] = {}
    if tmdb_ids:
        rows = await session.execute(
            select(Series.tmdb_id, Series.id, Series.slug).where(
                Series.tmdb_id.in_(tmdb_ids), *_visible(sees_restricted)
            )
        )
        by_tmdb = {int(t): (sid, slug) for t, sid, slug in rows if t is not None}

    by_title: dict[str, tuple[str, str]] = {}
    if normalized:
        rows = await session.execute(
            select(SeriesTitle.normalized, Series.id, Series.slug)
            .join(Series, Series.id == SeriesTitle.series_id)
            .where(SeriesTitle.normalized.in_(list(normalized)), *_visible(sees_restricted))
        )
        for norm, sid, slug in rows:
            by_title.setdefault(str(norm), (sid, slug))

    for card in candidates:
        hit = None
        if card.ids.tmdb_id:
            hit = by_tmdb.get(int(card.ids.tmdb_id))
        if hit is None:
            hit = by_title.get(normalize(card.title))
        if hit is not None:
            card.in_library = True
            card.in_library_slug = hit[1]


async def _mark_requested(
    session: AsyncSession, user_id: str, candidates: Sequence[RequestCandidate]
) -> None:
    """Flag the cards this member has already asked for, with the answer they got."""
    if not candidates:
        return
    # Computed here rather than read off `card.key`, and that is the whole fix.
    #
    # `key` is the card's identity *in this result set* — `dramadex:1065`, which is also what
    # React keys the list by. `dedupe_key` is its identity *as a stored row* — `title:bound by
    # love:2026`. The two namespaces never intersect, so matching one against the other could
    # never produce a hit, and this flag was dead for every result the search has ever
    # returned. Since the DramaDex client became the only search path, that is all of them.
    #
    # So ask the same question `create` will ask, with the same function, on the same fields.
    # A list of pairs rather than a dict keyed by the card: `RequestCandidate` is a pydantic
    # model and therefore unhashable, which a dict comprehension only reports at runtime.
    wanted = [(card, dedupe_key(card.ids, card.title, card.year)) for card in candidates]
    rows = await session.execute(
        select(SeriesRequest.dedupe_key, SeriesRequest.status).where(
            SeriesRequest.user_id == user_id,
            SeriesRequest.dedupe_key.in_(sorted({key for _, key in wanted})),
        )
    )
    known = {str(key): str(status) for key, status in rows}
    for card, key in wanted:
        status = known.get(key)
        if status is not None:
            card.requested = True
            card.request_status = status  # type: ignore[assignment]


def _candidate_from(
    found: dramadex.DramadexTitle, *, person: str = "", by_cast: bool = False
) -> RequestCandidate:
    watch = next((s for s in found.studios if s.is_watchable), None)
    return RequestCandidate(
        key=f"dramadex:{found.id}",
        title=found.primary_title,
        year=found.year,
        # Proxied through this app: DramaDex needs an API key on every route, and that key
        # must never reach a browser.
        poster_url=f"/api/library/dramadex/titles/{found.id}/poster",
        source_url=watch.watch_url if watch else None,
        provider=watch.name if watch else "DramaDex",
        # A real synopsis, not a search-engine extract — so unlike the web path, this one is
        # safe to store on the request. Real only because the page was refetched in detail
        # first: the search payload carries no `synopsis` key whatsoever, and this line spent
        # its whole life storing "" under this comment.
        snippet=(found.synopsis or "")[:400],
        matched_person=person,
        matched_by_cast=by_cast or bool(person),
        ids=DiscoveredIds(dramadex_id=str(found.id)),
    )


#: How many briefs each DramaDex search is read to, on every page alike.
#:
#: Fixed rather than derived from `offset`, and that is what keeps page three consistent with
#: page one. A cast match is "credited and *not* also a title hit"; reading the title ranking
#: only as deep as the current page made a show at title rank 50 a cast match on page one and
#: a title match again on page three — once on each. Reading the same window every time makes
#: the merged list a pure function of the indexer's answer. 200 is DramaDex's own cap on a
#: page and on a `?q=` ranking (`search_ids`), so the title window is the whole ranking.
SEARCH_WINDOW = dramadex.MAX_LIMIT

#: Safety bound on following `next_cursor` while filling a window.
_MAX_WINDOW_PAGES = 4

#: Upper bound on `offset`. The window is far shorter; past it a page is simply empty.
MAX_SEARCH_OFFSET = 1000


async def _dramadex_page(
    client: dramadex.DramadexClient, want: int, **params: Any
) -> list[dramadex.DramadexTitle] | None:
    """Up to `want` *brief* rows, in the indexer's order. `None` on failure, which is *not*
    the same as an empty page.

    Not an exception, because a member typing a title should never meet a stack trace because a
    container is restarting. But not `[]` either: that made a dead indexer, a rotated key and a
    5xx all indistinguishable from "no such show", and the screen then told the member to check
    their spelling for a title the household already owns.

    Briefs only. These rows decide the *order*; the synopsis a card needs comes from
    `DramadexClient.detailed`, which refetches each row from `titles/{id}` and is therefore run
    on the one page being returned (`_detail_slice`), never on the whole window.

    Follows `next_cursor` until `want` rows arrived. A failure after the first page keeps what
    already arrived: the indexer answered, and a shorter window is better than no results.
    """
    items: list[dramadex.DramadexTitle] = []
    seen: set[int] = set()
    cursor: str | None = None
    for _ in range(_MAX_WINDOW_PAGES):
        try:
            page = await client.search(
                limit=min(dramadex.MAX_LIMIT, want - len(items)), cursor=cursor, **params
            )
        except AppError as exc:
            log.info("dramadex wishlist search failed (%s)", exc.code)
            if cursor is None:
                return None
            break
        for found in page.items:
            if found.id not in seen:
                seen.add(found.id)
                items.append(found)
        cursor = page.next_cursor
        if not cursor or len(items) >= want or not page.items:
            break
    return items[:want]


async def _detail_slice(
    client: dramadex.DramadexClient, briefs: Sequence[dramadex.DramadexTitle]
) -> dict[int, dramadex.DramadexTitle]:
    """The returned page, refetched in detail — or the `GET /titles` snippet is always the
    empty string: the search payload sends no synopsis at all. See `DramadexClient.detailed`,
    which keeps a row's brief self when its own detail call fails."""
    page = await client.detailed(dramadex.SearchPage(items=list(briefs)))
    return {found.id: found for found in page.items}


def _name_key(value: str) -> str:
    return " ".join((value or "").casefold().split())


def _name_tier(name: str, query: str) -> int:
    """How well a person's name answers the typed text. Lower is better.

    0 the whole name, 1 the start of the name, 2 the start of one of its words, 3 anywhere.
    """
    name, query = _name_key(name), _name_key(query)
    if not query:
        return 3
    if name == query:
        return 0
    if name.startswith(query):
        return 1
    if any(word.startswith(query) for word in name.split()):
        return 2
    return 3


#: Rank of a cast match whose credit nobody resolved — `?person=` found it, but none of the
#: people `GET /people?q=` returned is credited on it (or their lookup failed).
_UNRESOLVED_TIER = 4

#: How much of the roster `GET /people?q=` is asked for. The indexer answers *alphabetically*,
#: not by relevance, so asking for five let "Adam Abbott" … "Adam Bell" crowd an exact "Adam"
#: out of the answer and left every one of his titles in the unresolved tier. 50 is the
#: client's (and the indexer's) cap; the roster is ranked here, by `_name_tier`.
PEOPLE_ROSTER = 50

#: How many of the best-ranked people have their credits fetched (one `GET /people/{id}` each).
_PEOPLE_DETAILS = 5

#: …raised to at most this many when more than `_PEOPLE_DETAILS` people are whole-name or
#: name-prefix matches, so a tie among strong matches is not cut by the alphabet either.
_PEOPLE_DETAILS_STRONG = 8


@dataclass(frozen=True)
class _People:
    """What the roster lookup resolved. `ok` is False when it failed (not when it was empty)."""

    tiers: dict[int, int]
    #: Title id → the name to print on a cast card for it. See `_dramadex_people`.
    names: dict[int, str]
    #: Printed on every cast card when the roster named exactly one person.
    sole: str
    ok: bool


async def _dramadex_people(client: dramadex.DramadexClient, text: str) -> _People:
    """Who the typed text is the name of, and how well each title's credit matches it.

    Empty on failure, like its siblings. `tiers` maps a title id to the best `_name_tier` of
    anyone credited on it, read from each chosen person's own record. That is what lets cast
    matches be ordered by *relevance*: `?person=` answers in (updated_at, id) order and never
    says whose name it matched, so without this a show starring "Adam" would rank wherever the
    last sync happened to leave it.

    WHO GETS NAMED ON A CARD. The card must not guess, so a name is printed only when it is
    known to be the person:

    * exactly one person in the whole roster answer → that person, on every cast card (the
      only person the indexer knows by that text);
    * otherwise exactly one *whole-name* match → that person, but only on the titles their own
      record credits them on. "Adam Daniel" beside "Adam Daniels" names Adam Daniel on his
      shows and nobody on the others;
    * otherwise nobody: the card says it matched the cast and stops.
    """
    try:
        roster = await client.people(text, limit=PEOPLE_ROSTER)
    except AppError as exc:
        log.info("dramadex people lookup failed (%s)", exc.code)
        return _People({}, {}, "", ok=False)

    def rank(person: dramadex.Person) -> tuple[int, str, int]:
        return (_name_tier(person.name, text), _name_key(person.name), person.id)

    ranked = sorted(roster, key=rank)
    strong = sum(1 for person in ranked if _name_tier(person.name, text) <= 1)
    chosen = ranked[: max(_PEOPLE_DETAILS, min(strong, _PEOPLE_DETAILS_STRONG))]

    async def credits(person: dramadex.Person) -> dramadex.Person | None:
        try:
            return await client.person(person.id)
        except AppError as exc:
            log.info("dramadex person %s lookup failed (%s)", person.id, exc.code)
            return None

    exact = [person for person in roster if _name_tier(person.name, text) == 0]
    tiers: dict[int, int] = {}
    names: dict[int, str] = {}
    for person, full in zip(
        chosen, await asyncio.gather(*(credits(p) for p in chosen)), strict=True
    ):
        if full is None:
            continue
        tier = _name_tier(person.name, text)
        for title in full.titles:
            tiers[title.id] = min(tier, tiers.get(title.id, tier))
            if len(exact) == 1 and person.id == exact[0].id:
                names[title.id] = person.name
    sole = roster[0].name if len(roster) == 1 else ""
    return _People(tiers, names, sole, ok=True)


#: The share of a wishlist page that cast matches may claim when there are any. Half, because
#: neither reading of a typed name is the obviously right one — "Adam" is a plausible title
#: word and a real actor — and starving either would make one of the two searches invisible.
PERSON_SHARE = 2


def _interleave(titled: Sequence[Any], credited: Sequence[Any], limit: int) -> list[Any]:
    """One ordered list out of the two rankings, built page by page.

    THE RULE. The list is cut into blocks of `limit` (one block = one page). Each block takes:

    1. up to `limit // PERSON_SHARE` cast matches are reserved (fewer if fewer remain);
    2. the rest of the block is filled with the next title matches, in DramaDex's relevance
       order;
    3. if titles ran out, the leftover room goes to more cast matches;
    4. the block lists its title matches first, then its cast matches.

    Block one is exactly what the single-page search always returned — titles first, but
    never so many that the cast matches fall off the page — and every later block applies the
    same rule to what is left. Both inputs are fixed lists, so the result is the same on every
    request and `merged[offset:offset + limit]` neither repeats nor skips across pages. It
    depends on `limit`, which is why the client keeps one page size for one query.
    """
    reserve = limit // PERSON_SHARE
    out: list[Any] = []
    t = c = 0
    while t < len(titled) or c < len(credited):
        cast = min(len(credited) - c, reserve)
        titles = min(len(titled) - t, limit - cast)
        cast = min(len(credited) - c, limit - titles)
        out.extend(titled[t : t + titles])
        out.extend(credited[c : c + cast])
        t += titles
        c += cast
    return out


@dataclass(frozen=True)
class _Window:
    """One query's complete answer from the indexer, before it is cut into pages."""

    titled: tuple[dramadex.DramadexTitle, ...]
    credited: tuple[dramadex.DramadexTitle, ...]
    confirmed: frozenset[int]
    #: Title id → person printed on its card (only for `confirmed` titles).
    names: dict[int, str]
    #: Both rankings answered (whether the roster did is tracked separately).
    complete: bool
    reached: bool
    #: Both rankings AND the roster answered, so the merged order is the real one. Only a
    #: stable window is cached, given a snapshot, or allowed to offer another page.
    stable: bool = False
    #: The id a client sends back with "load more" to get a slice of this exact window.
    snapshot: str | None = None


#: How long a query's window is reused, and how many queries are kept.
#:
#: "Load more" re-asks the same query seconds later, and rebuilding the window costs two
#: 200-row searches (each brief a poster and studio lookup in the catalogue) plus the roster.
#: Reusing it is cheaper. Short enough that a new sync shows up on a *new* search within a
#: minute; small enough to be irrelevant in memory. Only stable answers are stored: a failure
#: is never remembered.
WINDOW_TTL_SECONDS = 60.0
WINDOW_CACHE_SIZE = 64

#: How long a page-one answer can still be continued. The query cache above is for cost; this
#: one is for correctness. Page one hands out the window's `snapshot` id, and every "load
#: more" that sends it back is cut from that same list — so a sync, or the query cache
#: expiring and being rebuilt in a different order, can never repeat or skip a card across
#: the cut. Past this, the continuation is refused (409 `REQUEST_SEARCH_EXPIRED`) and the
#: client starts over from page one, rather than silently mixing two rankings. Sliding: each
#: page served keeps the snapshot alive for another five minutes.
SNAPSHOT_TTL_SECONDS = 300.0
SNAPSHOT_CACHE_SIZE = 64

_WindowKey = tuple[str, str, str]

_windows: OrderedDict[_WindowKey, tuple[float, _Window]] = OrderedDict()
_snapshots: OrderedDict[str, tuple[float, _WindowKey, _Window]] = OrderedDict()


def clear_search_cache() -> None:
    _windows.clear()
    _snapshots.clear()


def _window_key(client: dramadex.DramadexClient, text: str) -> _WindowKey:
    # The key itself is part of the in-memory cache key, so two configurations never share an
    # entry. It is kept as-is rather than digested: a fast digest of a secret buys nothing
    # here (the key already lives in memory on the client) and reads as password hashing.
    #
    # The text is the exact (whitespace-collapsed) string sent upstream, case and all. Folding
    # it here would let two queries the catalogue answers differently share an entry: Python's
    # `casefold()` turns "Straße" into "strasse", while the catalogue's lower()/ILIKE keeps
    # them apart.
    return (client.base_url, client.api_key, text)


def _cached_window(key: _WindowKey) -> _Window | None:
    hit = _windows.get(key)
    if hit is None:
        return None
    stored, window = hit
    if time.monotonic() - stored > WINDOW_TTL_SECONDS:
        _windows.pop(key, None)
        return None
    _windows.move_to_end(key)
    return window


def _store_window(key: _WindowKey, window: _Window) -> None:
    _windows[key] = (time.monotonic(), window)
    _windows.move_to_end(key)
    while len(_windows) > WINDOW_CACHE_SIZE:
        _windows.popitem(last=False)


def _snapshot_window(key: _WindowKey, snapshot: str) -> _Window | None:
    """The window page one was cut from, if it is still held — and only for the same query
    against the same indexer. An id from another query or household reads as expired."""
    hit = _snapshots.get(snapshot)
    if hit is None:
        return None
    stored, owner, window = hit
    if owner != key or time.monotonic() - stored > SNAPSHOT_TTL_SECONDS:
        if owner == key:
            _snapshots.pop(snapshot, None)
        return None
    _snapshots[snapshot] = (time.monotonic(), owner, window)
    _snapshots.move_to_end(snapshot)
    return window


def _store_snapshot(key: _WindowKey, window: _Window) -> None:
    assert window.snapshot is not None
    _snapshots[window.snapshot] = (time.monotonic(), key, window)
    _snapshots.move_to_end(window.snapshot)
    while len(_snapshots) > SNAPSHOT_CACHE_SIZE:
        _snapshots.popitem(last=False)


async def _dramadex_window(client: dramadex.DramadexClient, text: str) -> _Window:
    """The two rankings and the roster for `text` — from the cache when it is fresh.

    No lock: this runs on one event loop, and the dict is only touched between awaits. Two
    concurrent misses for one query both ask the indexer and the second store wins, which
    costs one redundant lookup and nothing else (each keeps its own snapshot id).
    """
    key = _window_key(client, text)
    cached = _cached_window(key)
    if cached is not None:
        return cached

    # Three lookups, raced. The third is what stops the card lying about whose name it is: the
    # indexer's `?person=` takes a *partial* name and never says which person it matched, so
    # echoing the query back printed "Reparto: «herr»" on twelve cards whose actual actor was
    # Marc Herrmann every time. `GET /people?q=` resolves that — see `_dramadex_people` for
    # when a card is allowed to name anybody.
    by_title, by_person, people = await asyncio.gather(
        _dramadex_page(client, SEARCH_WINDOW, query=text),
        _dramadex_page(client, SEARCH_WINDOW, person=text),
        _dramadex_people(client, text),
    )

    # Answered at all? `try_client` only reads two settings rows — it never opens a socket — so
    # without this the screen could say "we looked and found nothing" while nothing had been
    # asked. Either title search reaching the indexer is enough to call it reachable; the name
    # lookup is not, because an indexer with no `/people` route would read as an outage.
    reached = by_title is not None or by_person is not None
    complete = by_title is not None and by_person is not None
    titled = by_title or []
    credits = by_person or []

    # A title the *person* search also returned is marked even though the title search reached
    # it first. Measured on "Adam Daniel": seven cards came back by title, five of them his and
    # two coincidental, and without this the two look exactly as relevant as the five.
    confirmed = frozenset(found.id for found in credits)
    titled_ids = {found.id for found in titled}
    credited = sorted(
        (found for found in credits if found.id not in titled_ids),
        key=lambda found: (people.tiers.get(found.id, _UNRESOLVED_TIER), found.id),
    )
    names = {
        tid: (people.sole or people.names.get(tid, ""))
        for tid in confirmed
        if people.sole or tid in people.names
    }
    # A roster failure changes the cast order (everything falls to the unresolved tier), so it
    # counts as unstable too: the degraded order is neither stored nor continued.
    stable = complete and people.ok
    window = _Window(
        titled=tuple(titled),
        credited=tuple(credited),
        confirmed=confirmed,
        names=names,
        complete=complete,
        reached=reached,
        stable=stable,
        snapshot=secrets.token_urlsafe(12) if stable else None,
    )
    if stable:
        _store_window(key, window)
        _store_snapshot(key, window)
    return window


async def _dramadex_search(
    session: AsyncSession, text: str, limit: int, offset: int = 0, snapshot: str | None = None
) -> tuple[list[RequestCandidate], bool, bool, str | None]:
    """One page of wishlist cards from the household's own indexer, whether the indexer
    answered, whether there is another page, and the snapshot id to continue it with.

    Asked **twice**: once as a title and once as a person. DramaDex indexes the cast of ~2300
    titles and answers `?person=` on a case-insensitive partial name, and short drama is the
    genre where the actor is the thing a member remembers — these shows are retitled between
    platforms and the face is not. The calls are independent HTTP requests and touch no
    session, so they are raced.

    ORDER, which is what makes "load more" safe:

    * title matches keep DramaDex's relevance order — exact title or alias, then every term,
      then any term; ties broken by title id on the indexer's side;
    * cast-only matches are ranked by how well the credited person's name matches the text
      (`_name_tier`: whole name, name prefix, word prefix, anywhere, unresolved), ties by
      title id;
    * the two are merged by `_interleave`, de-duplicated by key across the whole list, and
      the page is `merged[offset:offset + limit]`.

    Only that page is refetched in detail.

    `key` is the DramaDex id, which makes it stable across spellings — the same show found by
    two different queries collapses to one wishlist row instead of two, and it is also what
    de-duplicates a title that both searches return.
    """
    client = await dramadex.try_client(session)
    if client is None:
        return [], False, False, None

    if offset > 0 and snapshot:
        # A continuation that names its page one is cut from exactly that list, or refused.
        # Rebuilding instead would apply the old offset to whatever the indexer ranks *now* —
        # a sync in between repeats or skips cards with nothing on screen to say so.
        held = _snapshot_window(_window_key(client, text), snapshot)
        if held is None:
            raise AppError(
                "REQUEST_SEARCH_EXPIRED",
                "These search results expired; search again from the first page",
                409,
                {"offset": offset},
            )
        window = held
    else:
        # No snapshot: page one, or a client from before snapshots existed (which keeps the
        # older best-effort behaviour of reusing or rebuilding the query's window).
        window = await _dramadex_window(client, text)

    # A later page needs the *same* list page one was cut from. If either ranking failed, the
    # merged list is a different one — offset 10 of a title-only list skips cast cards page one
    # never showed — and an empty 200 would read as "that was the last page": the button
    # disappears and nothing says why. So a continuation fails loudly instead, and the client
    # keeps what it has and offers a retry. Page one keeps its old behaviour: whatever answered
    # is shown, because something beats nothing when there is no earlier page to protect.
    if offset > 0 and not window.complete:
        raise AppError(
            "DRAMADEX_UNREACHABLE",
            "Could not reach DramaDex for the next page",
            502,
            {"offset": offset},
        )

    merged: list[dramadex.DramadexTitle] = []
    seen: set[int] = set()
    for found in _interleave(window.titled, window.credited, limit):
        if found.id not in seen:
            seen.add(found.id)
            merged.append(found)

    page = merged[offset : offset + limit]
    # Another page is only offered from a stable window. Page one built while a ranking or the
    # roster was down is a different list from the one a later request would cut (the cast
    # cards it lacked, or ranked differently, take slots once the indexer recovers), so it
    # shows what it has and stops there — the member searches again to see the rest.
    has_more = window.stable and len(merged) > offset + limit
    detailed = await _detail_slice(client, page) if page else {}
    cards = [
        _candidate_from(
            detailed.get(found.id, found),
            person=window.names.get(found.id, ""),
            by_cast=found.id in window.confirmed,
        )
        for found in page
    ]
    return cards, window.reached, has_more, window.snapshot if has_more else None


async def search(
    session: AsyncSession,
    user: User,
    query: str,
    *,
    limit: int = DEFAULT_SEARCH_LIMIT,
    offset: int = 0,
    snapshot: str | None = None,
    short_drama: bool = False,
) -> RequestSearchResults:
    """What a member sees when they type a title into the request box.

    The two providers are asked **at once**, and the shape of this function is what makes that
    safe. An `AsyncSession` cannot be used by two coroutines at the same time, so both
    configurations are resolved first, sequentially, off the session; only the network calls
    are raced; and every database read afterwards is sequential again. Gathering the two
    provider calls with the session still in hand would interleave two sets of queries on one
    connection, which fails somewhere else entirely and looks like anything but its cause.
    """
    text = " ".join((query or "").split())
    limit = max(1, min(limit, MAX_SEARCH_LIMIT))
    offset = max(0, min(offset, MAX_SEARCH_OFFSET))
    if not text:
        return RequestSearchResults(query="", limit=limit)

    # --- DramaDex first, and usually last ---
    #
    # The household's own index of DramaBox and ReelShort. When it is connected it answers
    # this question completely: a title, a year, a synopsis, a poster and the link to the
    # platform — for the exact genre the two providers below do not carry. Measured against
    # this library it resolves 11 of 17 series where the web search resolved 1.
    #
    # So when it answers, nothing else is asked. The providers below are not a second opinion;
    # they are what this screen did before an index existed, and mixing a real record with
    # search-engine guesses gives a member two cards for one show and no way to tell which is
    # the show.
    dramadex_cards, reached, has_more, snapshot_id = await _dramadex_search(
        session, text, limit, offset, snapshot
    )
    if dramadex_cards:
        await _mark_in_library(session, dramadex_cards, sees_restricted=user.sees_restricted)
        await _mark_requested(session, user.id, dramadex_cards)
        return RequestSearchResults(
            query=text,
            providers=["dramadex"],
            configured=True,
            results=dramadex_cards[:limit],
            has_more=has_more,
            offset=offset,
            limit=limit,
            snapshot=snapshot_id,
        )

    # Nothing else to ask.
    #
    # This used to fall through to TMDB and a SearXNG web search. Both are gone: TMDB does not
    # catalogue vertical short drama, and the web search returned links rather than records —
    # between them they resolved two of this library's seventeen series, where DramaDex
    # resolves all seventeen. An empty answer is now an honest one, and asking by name is the
    # path that never needed a provider at all.
    # `providers` names who actually *answered*, not who is configured. An indexer that is set
    # up but unreachable reports an empty list, which is how the page tells "we asked and there
    # is nothing" apart from "we could not ask" — the two used to render as the same sentence,
    # the one that blames the member's spelling.
    connected = await dramadex.try_client(session) is not None
    return RequestSearchResults(
        query=text,
        providers=["dramadex"] if reached else [],
        configured=connected,
        results=[],
        offset=offset,
        limit=limit,
    )


# --- Reading -----------------------------------------------------------------------------------


def _ids_of(row: SeriesRequest) -> DiscoveredIds:
    """Reassemble the identifiers from the two columns and the blob they live in."""
    extra = row.external_ids or {}
    return DiscoveredIds(
        tmdb_id=row.tmdb_id,
        tmdb_kind="tv" if row.tmdb_id else None,
        imdb_id=row.imdb_id,
        mydramalist_id=extra.get("mydramalist"),
        dramaboxdb_id=extra.get("dramaboxdb"),
        dramaboxdb_slug=extra.get("dramaboxdbSlug"),
        wikidata_id=extra.get("wikidata"),
        wikipedia_title=extra.get("wikipedia"),
        wikipedia_lang=extra.get("wikipediaLang"),
        dramadex_id=extra.get("dramadex"),
    )


def _series_ref(row: SeriesRequest, *, sees_restricted: bool) -> RequestSeriesRef | None:
    """The link from a wishlist row to the series that answered it.

    A request fulfilled with a series this member may not see reads exactly like one an admin
    marked fulfilled without binding anything: status `fulfilled`, no link. That shape already
    exists and the member already understands it, so nothing new has to be explained to them —
    and the title they see stays the one they typed, never the one on the shelf.
    """
    series = row.series
    if series is None:
        return None
    if series.restricted and not sees_restricted:
        return None
    return RequestSeriesRef(id=series.id, slug=series.slug, title=series.title)


def request_out(
    row: SeriesRequest, *, sees_restricted: bool, already_existed: bool = False
) -> SeriesRequestOut:
    return SeriesRequestOut(
        id=row.id,
        title=row.title,
        year=row.year,
        poster_url=row.poster_url,
        source_url=row.source_url,
        provider=row.source_domain,
        ids=_ids_of(row),
        note=row.note,
        status=row.status,  # type: ignore[arg-type]
        admin_note=row.admin_note,
        series=_series_ref(row, sees_restricted=sees_restricted),
        created_at=row.created_at,
        updated_at=row.updated_at,
        resolved_at=row.resolved_at,
        already_existed=already_existed,
        unseen=row.awaits_the_requester,
    )


def admin_request_out(row: SeriesRequest, *, also_requested_by: int = 0) -> AdminSeriesRequestOut:
    # Admin-facing, and an admin sees everything: this must not be filtered, or the person
    # doing the classifying would be the one person unable to see what they classified.
    base = request_out(row, sees_restricted=True)
    requester = row.user
    return AdminSeriesRequestOut(
        **base.model_dump(),
        requester=RequestRequester(
            id=requester.id,
            display_name=requester.display_name,
            email=requester.email,
            avatar_url=avatar_url(requester.id),
        ),
        resolved_by_name=row.resolved_by.display_name if row.resolved_by else None,
        also_requested_by=also_requested_by,
    )


async def list_for_user(session: AsyncSession, user: User) -> list[SeriesRequestOut]:
    """A member's own list, newest first. Open requests float to the top of it."""
    rows = (
        await session.execute(
            select(SeriesRequest)
            .where(SeriesRequest.user_id == user.id)
            .order_by(SeriesRequest.created_at.desc())
            .limit(MAX_OWN_REQUESTS)
        )
    ).scalars()
    return [request_out(row, sees_restricted=user.sees_restricted) for row in rows]


async def acknowledge(session: AsyncSession, user: User) -> int:
    """Mark this member's terminal answers as seen. Returns how many were.

    All of them at once, on visiting the wishlist, rather than one per row: the alert says
    "there is news", the page *is* the news, and asking somebody to dismiss six things they
    have just read is a chore invented by the software.

    Scoped to `user.id` in the query itself. A member acknowledging somebody else's request
    would be a quiet cross-account write, and this route is reachable by every member.
    """
    rows = (
        (
            await session.execute(
                select(SeriesRequest).where(
                    SeriesRequest.user_id == user.id,
                    SeriesRequest.seen_at.is_(None),
                    SeriesRequest.status.in_([RequestStatus.FULFILLED, RequestStatus.DECLINED]),
                )
            )
        )
        .scalars()
        .all()
    )
    now = utcnow()
    for row in rows:
        row.seen_at = now
    if rows:
        await session.commit()
    return len(rows)


async def get_or_404(session: AsyncSession, request_id: str) -> SeriesRequest:
    row = await session.get(SeriesRequest, request_id)
    if row is None:
        raise NotFound("Request", "REQUEST_NOT_FOUND")
    return row


# --- Asking ------------------------------------------------------------------------------------


async def _already_in_library(
    session: AsyncSession, payload: RequestCreateIn, *, sees_restricted: bool
) -> Series | None:
    """The series the household already has, when this request names one.

    Same two routes as the search's badge, run again at write time rather than trusted from
    the client: the search result a member is acting on may be minutes old, and in that window
    somebody may have added the show.

    Filtered on the same predicate as the badge, and for the same reason: the conflict this
    feeds raises `REQUEST_ALREADY_IN_LIBRARY` *quoting the title back*, so an unfiltered lookup
    would answer "we have Fatal Seduction" to the one member who is not allowed to know that.
    """
    if payload.ids.tmdb_id:
        found = (
            (
                await session.execute(
                    select(Series).where(
                        Series.tmdb_id == payload.ids.tmdb_id,
                        *_visible(sees_restricted),
                    )
                )
            )
            .scalars()
            .first()
        )
        if found is not None:
            return found

    normalized = normalize(payload.title)
    if not normalized:
        return None
    return (
        (
            await session.execute(
                select(Series)
                .join(SeriesTitle, SeriesTitle.series_id == Series.id)
                .where(
                    or_(
                        SeriesTitle.normalized == normalized,
                        Series.sort_title == normalized,
                    ),
                    *_visible(sees_restricted),
                )
                .limit(1)
            )
        )
        .scalars()
        .first()
    )


async def create(session: AsyncSession, user: User, payload: RequestCreateIn) -> SeriesRequestOut:
    """Write the note, or hand back the one that is already there.

    Three outcomes, and only one of them is a new row:

    * The library already has it → `REQUEST_ALREADY_IN_LIBRARY`, carrying the slug. Being told
      "it is here, go watch it" is the answer the member actually wanted.
    * This member already asked → their existing row, with `alreadyExisted`. Including when the
      answer was *no*: burying a decline under a fresh identical request helps nobody.
    * Otherwise → a new pending row.
    """
    existing_series = await _already_in_library(
        session, payload, sees_restricted=user.sees_restricted
    )
    if existing_series is not None:
        raise Conflict(
            "REQUEST_ALREADY_IN_LIBRARY",
            f"{payload.title} is already in the library",
        )

    key = dedupe_key(payload.ids, payload.title, payload.year)
    duplicate = (
        (
            await session.execute(
                select(SeriesRequest).where(
                    SeriesRequest.user_id == user.id, SeriesRequest.dedupe_key == key
                )
            )
        )
        .scalars()
        .first()
    )
    if duplicate is not None:
        return request_out(duplicate, sees_restricted=user.sees_restricted, already_existed=True)

    source_url = payload.source_url if _is_http_url(payload.source_url) else None
    row = SeriesRequest(
        user_id=user.id,
        title=payload.title,
        year=payload.year,
        poster_url=safe_poster_url(payload.poster_url),
        source_url=source_url,
        # Derived from the URL rather than taken from the client: this is the field an admin
        # reads to decide how much to trust the row, so it has to describe the link that is
        # actually on it.
        source_domain=_domain(source_url),
        tmdb_id=payload.ids.tmdb_id,
        imdb_id=payload.ids.imdb_id,
        external_ids=_clean_ids(payload.ids),
        dedupe_key=key,
        note=payload.note,
        status=RequestStatus.PENDING,
    )
    session.add(row)
    try:
        await session.flush()
    except IntegrityError:
        # Lost a race with the member's own second click. The unique constraint did its job;
        # read the winner back and report it the same way the duplicate branch above does.
        await session.rollback()
        winner = (
            (
                await session.execute(
                    select(SeriesRequest).where(
                        SeriesRequest.user_id == user.id, SeriesRequest.dedupe_key == key
                    )
                )
            )
            .scalars()
            .first()
        )
        if winner is None:
            raise
        return request_out(winner, sees_restricted=user.sees_restricted, already_existed=True)

    await session.commit()
    await session.refresh(row)
    return request_out(row, sees_restricted=user.sees_restricted)


async def delete_own(session: AsyncSession, user: User, request_id: str) -> None:
    """A member withdrawing their own request, in any state.

    Any state including declined: the list is theirs, and a member who wants to clear a "no"
    off their own screen should not have to ask an admin to do it. It does not un-decline
    anything — asking again writes a new pending row, which is the correct outcome when
    circumstances have changed.
    """
    row = await get_or_404(session, request_id)
    if row.user_id != user.id:
        raise NotFound("Request", "REQUEST_NOT_FOUND")
    await session.delete(row)
    await session.commit()


# --- Answering ---------------------------------------------------------------------------------


async def _also_requested_counts(
    session: AsyncSession, rows: Sequence[SeriesRequest]
) -> dict[str, int]:
    """For each row's key, how many *other* members asked for the same thing.

    One grouped query for the whole page rather than one per row. The count excludes the row's
    own requester, so the number reads as "and N others".
    """
    keys = {row.dedupe_key for row in rows}
    if not keys:
        return {}
    found = await session.execute(
        select(SeriesRequest.dedupe_key, func.count(func.distinct(SeriesRequest.user_id)))
        .where(SeriesRequest.dedupe_key.in_(list(keys)))
        .group_by(SeriesRequest.dedupe_key)
    )
    return {str(key): max(0, int(count) - 1) for key, count in found}


async def list_all(
    session: AsyncSession,
    *,
    status: str | None = None,
    page: int = 1,
    page_size: int = 25,
) -> tuple[list[AdminSeriesRequestOut], int]:
    """The admin's queue. Open requests first, then newest — the order they get worked in."""
    where = [SeriesRequest.status == status] if status else []

    total = int(
        await session.scalar(select(func.count()).select_from(SeriesRequest).where(*where)) or 0
    )
    rows = list(
        (
            await session.execute(
                select(SeriesRequest)
                .where(*where)
                .order_by(
                    # `pending` and `approved` sort before the settled two. A CASE rather than
                    # alphabetical luck: "approved" happens to sort first alphabetically and
                    # "declined" would land between the open ones.
                    SeriesRequest.status.notin_([RequestStatus.PENDING, RequestStatus.APPROVED]),
                    SeriesRequest.created_at.desc(),
                )
                .offset(max(0, (page - 1) * page_size))
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )

    counts = await _also_requested_counts(session, rows)
    return (
        [admin_request_out(row, also_requested_by=counts.get(row.dedupe_key, 0)) for row in rows],
        total,
    )


async def counts(session: AsyncSession) -> RequestCounts:
    rows = await session.execute(
        select(SeriesRequest.status, func.count()).group_by(SeriesRequest.status)
    )
    tally = {str(status): int(count) for status, count in rows}
    return RequestCounts(
        pending=tally.get(RequestStatus.PENDING, 0),
        approved=tally.get(RequestStatus.APPROVED, 0),
        fulfilled=tally.get(RequestStatus.FULFILLED, 0),
        declined=tally.get(RequestStatus.DECLINED, 0),
        total=sum(tally.values()),
    )


async def update(
    session: AsyncSession, admin: User, request_id: str, patch: RequestPatchIn
) -> AdminSeriesRequestOut:
    """The admin's answer.

    `resolved_at` and `resolved_by` are stamped when the status moves to a settled state and
    cleared when it moves back to an open one, so a request reopened after a mistaken decline
    does not keep claiming it was answered.
    """
    row = await get_or_404(session, request_id)

    if patch.series_id is not None:
        if patch.series_id == "":
            row.series_id = None
        else:
            series = await session.get(Series, patch.series_id)
            if series is None:
                raise NotFound("Series", "SERIES_NOT_FOUND")
            row.series_id = series.id

    if patch.admin_note is not None:
        row.admin_note = patch.admin_note.strip() or None

    # Recorded before the commit, because after it the comparison is gone. Only a *transition*
    # into fulfilled sends mail: an admin editing the note on a request that was already
    # delivered must not post the announcement again.
    became_ready = patch.status == RequestStatus.FULFILLED and row.status != RequestStatus.FULFILLED
    became_approved = (
        patch.status == RequestStatus.APPROVED and row.status != RequestStatus.APPROVED
    )

    if patch.status is not None and patch.status != row.status:
        row.status = patch.status
        if patch.status in (RequestStatus.FULFILLED, RequestStatus.DECLINED):
            row.resolved_at = utcnow()
            row.resolved_by_user_id = admin.id
        else:
            row.resolved_at = None
            row.resolved_by_user_id = None

    if became_approved:
        from app.services.request_acquisition import queue_search

        await queue_search(
            session,
            row,
            created_by=admin.id,
            languages=patch.languages,
            review=patch.review_before_download,
        )
    if patch.status == RequestStatus.DECLINED:
        from app.services.request_acquisition import latest_job
        from app.workers.queue import request_cancel

        job = await latest_job(session, row.id)
        if job is not None and job.status in {"queued", "running"}:
            job.cancel_requested = True
            if job.status == "queued":
                job.status = "canceled"
                job.finished_at = utcnow()
            else:
                request_cancel(job.id)
    await session.commit()
    await session.refresh(row)

    if became_ready:
        await _announce_ready(session, row)
    tally = await _also_requested_counts(session, [row])
    return admin_request_out(row, also_requested_by=tally.get(row.dedupe_key, 0))


async def _announce_ready(session: AsyncSession, row: SeriesRequest) -> None:
    """Tell the requester their title arrived.

    Never raises. A wishlist row that was delivered has been delivered whether or not SMTP was
    reachable, and turning a working admin action into a 500 over a mail server would be the
    tail wagging the dog. The in-app alert (`seen_at`) is the reliable half; this is the half
    that reaches somebody who is not in the app — which, for a household that travels, is when
    it matters most.

    Unconfigured SMTP is silent rather than logged as a warning: a fresh install has no mail
    and that is a state, not a fault.
    """
    requester = row.user
    if requester is None or not requester.email:
        return

    settings = get_settings()
    public = settings.public_url.rstrip("/")
    # The series when it is linked, the wishlist when it is not — an admin can mark a request
    # fulfilled without binding it, and a mail whose only link 404s is worse than no link.
    series = await session.get(Series, row.series_id) if row.series_id else None
    # Same rule for a series this requester may not see: the link would 404 on them and the
    # subject line would carry a title they are not allowed to be told. Treated as unbound —
    # they still learn their request was answered, and the mail sends them to their wishlist,
    # where it reads fulfilled with no link, exactly as the page shows it.
    if series is not None and series.restricted and not requester.sees_restricted:
        series = None
    target = f"{public}/series/{quote(series.slug)}" if series else f"{public}/requests"

    try:
        await send_mail(
            session,
            requester.email,
            "request_ready",
            requester.locale,
            {
                "display_name": requester.display_name or "",
                "title": series.title if series else row.title,
                "series_year": (series.year if series else row.year) or "",
                "series_url": target,
                "poster_path": series.poster_path if series else None,
                "admin_note": row.admin_note or "",
            },
        )
    except MailNotConfigured:
        return
    except Exception:
        log.warning("Could not tell %s their request landed", requester.email, exc_info=True)


async def delete_any(session: AsyncSession, request_id: str) -> None:
    row = await get_or_404(session, request_id)
    await session.delete(row)
    await session.commit()


__all__ = [
    "DEFAULT_SEARCH_LIMIT",
    "MAX_OWN_REQUESTS",
    "MAX_SEARCH_LIMIT",
    "MAX_SEARCH_OFFSET",
    "admin_request_out",
    "counts",
    "create",
    "dedupe_key",
    "delete_any",
    "delete_own",
    "get_or_404",
    "list_all",
    "list_for_user",
    "request_out",
    "safe_poster_url",
    "search",
    "update",
]
