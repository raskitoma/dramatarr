"""Wishlist routes — `/api/requests`.

Every route here is a member's own: they search, they ask, they see what they asked for, they
withdraw it. Nothing is admin-gated, and nothing needs to be — the one route that could leak
across members (`GET /`) is scoped to the caller in SQL rather than filtered afterwards, and
the two write routes take the row's owner from the session rather than from the request.

The admin's side of the same table lives in `app.api.admin`, deliberately: `/api/admin/*` is
gated at the router, so an admin-only route placed here would be one `require_admin` away from
being an accident. Splitting by audience rather than by table is what makes "another member can
never see who asked for what" true by construction.

This router reaches TMDB and the household's SearXNG instance on a member's behalf, which is
the one thing worth noticing about it: those are the same two providers the admin screens
already use, called through the same services, with the keys never leaving the server. It
fetches no video, queues no job, and writes nothing outside `series_requests`.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query

from app.api.deps import CurrentUser, SessionDep
from app.schemas.common import Ok
from app.schemas.requests import (
    RequestCreateIn,
    RequestSearchResults,
    SeriesRequestOut,
)
from app.services import requests as requests_service

router = APIRouter(prefix="/requests", tags=["requests"])


@router.get("/search", response_model=RequestSearchResults)
async def search_requests(
    session: SessionDep,
    user: CurrentUser,
    q: Annotated[str, Query(min_length=1, max_length=200)],
    limit: Annotated[int, Query(ge=1, le=requests_service.MAX_SEARCH_LIMIT)] = (
        requests_service.DEFAULT_SEARCH_LIMIT
    ),
    offset: Annotated[int, Query(ge=0, le=requests_service.MAX_SEARCH_OFFSET)] = 0,
    snapshot: Annotated[str | None, Query(max_length=64)] = None,
    short_drama: Annotated[bool, Query(alias="shortDrama")] = False,
) -> RequestSearchResults:
    """Find something to ask for.

    Answers from TMDB and SearXNG together, marking the cards the library already holds and
    the ones this member has already requested — both questions are cheaper to answer here
    than to discover after clicking.

    An unconfigured provider is not an error: the response says which sources answered, and a
    member can still ask for a title by name when none did.

    `shortDrama=true` narrows the search to the household's configured platforms and skips
    TMDB entirely. TMDB's catalogue is conventional television, so for a vertical-drama query
    the closest thing it has is the ordinary series that most resembles the title — which is
    exactly the noise this mode removes.

    Paged: `limit` results (10 by default) from `offset`, in relevance order, with `hasMore`
    saying whether to offer "load more". Page one returns a `snapshot` id; sending it back
    with each later `offset` slices that same ranked list, so walking `offset` by `limit`
    neither repeats nor skips a card even if the indexer syncs in between. An expired snapshot
    is a 409 `REQUEST_SEARCH_EXPIRED`: start again from page one.
    """
    return await requests_service.search(
        session, user, q, limit=limit, offset=offset, snapshot=snapshot, short_drama=short_drama
    )


@router.post("/acknowledge", response_model=Ok)
async def acknowledge(session: SessionDep, user: CurrentUser) -> Ok:
    """Mark this member's answered requests as read.

    Called by the wishlist when it opens, because the page is the notification — there is
    nothing to click "dismiss" on that reading it has not already done.
    """
    await requests_service.acknowledge(session, user)
    return Ok()


@router.get("", response_model=list[SeriesRequestOut])
@router.get("/", response_model=list[SeriesRequestOut], include_in_schema=False)
async def my_requests(session: SessionDep, user: CurrentUser) -> list[SeriesRequestOut]:
    """This member's own list and the answers on it. Never anybody else's."""
    return await requests_service.list_for_user(session, user)


@router.post("", response_model=SeriesRequestOut, status_code=201)
@router.post("/", response_model=SeriesRequestOut, status_code=201, include_in_schema=False)
async def create_request(
    session: SessionDep, user: CurrentUser, body: RequestCreateIn
) -> SeriesRequestOut:
    """Ask for something.

    Takes a card from the search, or a title typed by hand — `ids` may be empty, and a request
    with nothing but a title is a perfectly good request. Asking for something the library
    already has is refused with `REQUEST_ALREADY_IN_LIBRARY`; asking twice for the same thing
    returns the row that already exists rather than a second one.
    """
    return await requests_service.create(session, user, body)


@router.delete("/{request_id}", response_model=Ok)
async def delete_request(session: SessionDep, user: CurrentUser, request_id: str) -> Ok:
    """Withdraw one of your own. Another member's id answers `REQUEST_NOT_FOUND`, not 403 —
    whether a request exists is itself something only its owner should learn."""
    await requests_service.delete_own(session, user, request_id)
    return Ok()


__all__ = ["router"]
