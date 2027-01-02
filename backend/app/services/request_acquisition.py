"""Approval -> provider/language discovery -> optional review -> persistent download job."""

from __future__ import annotations

from typing import Any

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import AppError
from app.models import Job, JobStatus, JobType, RequestStatus, SeriesRequest
from app.services.acquisition import (
    ROUTE_DRAMAFREN,
    ROUTE_FREEDRAMA,
    ROUTE_REELFREN,
    EngineTimeout,
    _catalogue_title_id,
    engine_events,
    freedrama_show,
    provider_edition,
    resolve_direct_candidates,
    source_route,
    validate_source,
)
from app.workers.queue import JobCanceled, JobContext, enqueue


async def latest_job(session: AsyncSession, request_id: str) -> Job | None:
    return await session.scalar(
        select(Job)
        .where(
            Job.payload["requestId"].as_string() == request_id,
            Job.type.in_([JobType.FIND_SOURCE, JobType.DOWNLOAD_SERIES]),
        )
        .order_by(Job.created_at.desc(), Job.id.desc())
        .limit(1)
    )


def _request_searches(request_id: str) -> Select[tuple[Job]]:
    return select(Job).where(
        Job.type == JobType.FIND_SOURCE,
        Job.payload["requestId"].as_string() == request_id,
    )


async def cached_search(session: AsyncSession, row: SeriesRequest) -> Job | None:
    if row.status != RequestStatus.APPROVED:
        return None
    searches = await session.scalars(
        _request_searches(row.id)
        .where(Job.status == JobStatus.SUCCEEDED)
        .order_by(Job.created_at.desc(), Job.id.desc())
    )
    return next(
        (
            job
            for job in searches
            if job.payload.get("candidates") and job.payload.get("sourceUrl") == row.source_url
        ),
        None,
    )


async def clear_cached_searches(session: AsyncSession, request_id: str) -> None:
    for search in await session.scalars(_request_searches(request_id)):
        if "candidates" in search.payload:
            search.payload = {k: v for k, v in search.payload.items() if k != "candidates"}


async def queue_search(
    session: AsyncSession,
    row: SeriesRequest,
    *,
    created_by: str | None,
    languages: list[str] | None = None,
    review: bool = True,
    refresh: bool = False,
) -> Job:
    if row.status != RequestStatus.APPROVED:
        raise AppError("INVALID_PAYLOAD", "The request must be approved", 409)
    current = await latest_job(session, row.id)
    if current is not None and current.status in {JobStatus.QUEUED, JobStatus.RUNNING}:
        return current
    preferred = languages or ["es", "en"]
    if not refresh:
        cached = await cached_search(session, row)
        if (
            cached
            and cached.payload.get("languages") == preferred
            and (cached.payload.get("reviewBeforeDownload", True) == review)
        ):
            return cached
    job = await enqueue(
        session,
        JobType.FIND_SOURCE,
        {
            "requestId": row.id,
            "title": row.title,
            "sourceUrl": row.source_url,
            "languages": preferred,
            "reviewBeforeDownload": review,
            # An explicit refresh asks Dramafren again; rebuilding the same catalogue pages
            # would only repeat the results the admin is refreshing away from.
            **({"forceSearch": True} if refresh else {}),
            "acquisition": {"stage": "searching"},
        },
        created_by_id=created_by,
    )
    job.max_attempts = 1
    return job


async def confirm_candidate(
    session: AsyncSession,
    row: SeriesRequest,
    search: Job,
    url: str,
    created_by: str | None,
) -> Job:
    if row.status != RequestStatus.APPROVED or search.payload.get("requestId") != row.id:
        raise AppError("INVALID_PAYLOAD", "Request is not approved for this search", 409)
    current = await latest_job(session, row.id)
    if (
        current
        and current.type == JobType.DOWNLOAD_SERIES
        and current.status
        in {
            JobStatus.QUEUED,
            JobStatus.RUNNING,
            JobStatus.SUCCEEDED,
        }
    ):
        return current
    if (
        search.type != JobType.FIND_SOURCE
        or search.status != JobStatus.SUCCEEDED
        or search.payload.get("sourceUrl") != row.source_url
    ):
        raise AppError("INVALID_PAYLOAD", "Search has not completed", 409)
    candidate = next((c for c in search.payload.get("candidates", []) if c.get("url") == url), None)
    if candidate is None:
        raise AppError("URL_NOT_ALLOWED", "Select a result from this search", 400)
    job = await enqueue(
        session,
        JobType.DOWNLOAD_SERIES,
        {
            "requestId": row.id,
            "title": row.title,
            "url": validate_source(url),
            "language": candidate.get("language"),
            "provider": candidate.get("provider"),
            # Decided by the URL being downloaded: a freedrama.ai show page goes to FreeDrama,
            # everything else keeps the Dramafren path exactly as before.
            "route": source_route(url),
            **_direct_extras(search, candidate, manual=True),
            "acquisition": {"stage": "queued"},
        },
        created_by_id=created_by,
    )
    job.max_attempts = 1
    return job


def _direct_extras(
    search: Job, candidate: dict[str, Any], *, manual: bool = False
) -> dict[str, Any]:
    """What a download of a catalogue-built page needs to fall back on: the preferences a
    follow-up search would reuse and, for automatic acquisition only, the same page in the
    search's other languages.

    A `manual` confirmation is the admin choosing one language. Its page missing must not
    turn into a download of another language nobody confirmed: it gets no other languages,
    and its follow-up search always comes back for review.
    """
    if not candidate.get("directFromCatalogue"):
        return {}
    others = (
        []
        if manual
        else [
            validate_source(c["url"])
            for c in search.payload.get("candidates", [])
            if c.get("directFromCatalogue")
            and c.get("url")
            and c.get("url") != candidate.get("url")
        ]
    )
    return {
        "directFromCatalogue": True,
        "fallbackUrls": others,
        "languages": search.payload.get("languages") or ["es", "en"],
        "reviewBeforeDownload": True
        if manual
        else search.payload.get("reviewBeforeDownload", True),
    }


async def _resolve_from_catalogue(ctx: JobContext, row: SeriesRequest) -> bool:
    """Stores watch pages built from an id the request already names; False when none is known."""
    payload = ctx.job.payload or {}
    candidates = await resolve_direct_candidates(ctx.session, row, payload.get("languages"))
    await ctx.session.commit()
    if not candidates:
        return False
    ctx.job.payload = {
        **ctx.job.payload,
        "candidates": candidates,
        "searchErrors": [],
        "acquisition": {
            "stage": "awaiting_review",
            "candidatesCount": len(candidates),
            "resolution": "catalogue_direct",
        },
    }
    await ctx.progress(100, "Resolved direct source from catalogue")
    return True


async def _freedrama_reelfren_providers(session: AsyncSession, row: SeriesRequest) -> list[str]:
    """Narrows ReelFren search to the request's Dramadex studio (blinkdrama or melolo) when known."""
    title_id = _catalogue_title_id(row)
    if title_id is not None:
        from app.services import dramadex

        client = await dramadex.try_client(session)
        if client is not None:
            try:
                title = await client.title(title_id)
                if title is not None:
                    keys = [
                        s.key.lower()
                        for s in title.studios
                        if (s.key or "").lower() in {"blinkdrama", "melolo"}
                    ]
                    if keys:
                        return list(dict.fromkeys(keys))
            except Exception:
                pass
    return ["blinkdrama", "melolo"]


def _freedrama_fallback_candidate(row: SeriesRequest) -> dict[str, Any] | None:
    show = freedrama_show(row.source_url)
    if show is None:
        return None
    lang, slug, id8 = show
    return {
        "title": row.title,
        "url": f"https://freedrama.ai/{lang}/show/{slug}-{id8}",
        "provider": "freedrama",
        "language": lang or "en",
        "externalId": id8,
        "episodes": None,
        "idMatch": True,
        "titleMatch": False,
        "route": ROUTE_FREEDRAMA,
    }


async def _run_engine_discover(
    ctx: JobContext,
    discover_payload: dict[str, Any],
    *,
    searching_label: str,
    timeout: int,
) -> dict[str, Any] | None:
    result: dict[str, Any] | None = None
    async for event in engine_events(ctx, "discover", discover_payload, overall_timeout=timeout):
        if event.get("kind") == "complete":
            result = event
        else:
            ctx.job.payload = {
                **ctx.job.payload,
                "acquisition": {
                    "stage": "searching",
                    "provider": event.get("provider"),
                    "language": event.get("language"),
                },
            }
            await ctx.progress(10, str(event.get("message") or searching_label))
    return result


async def handle_find_source(ctx: JobContext) -> None:
    payload = ctx.job.payload or {}
    row = await ctx.session.get(SeriesRequest, payload.get("requestId"))
    if row is None or row.status != RequestStatus.APPROVED:
        raise JobCanceled
    # Release the read transaction before progress writes use the separate control session.
    await ctx.session.commit()
    settings = get_settings()
    url_route = source_route(row.source_url)
    # Direct catalogue resolution: works for Dramafren ids and direct reelfren.net URLs.
    # FreeDrama URLs use their own resolution (ReelFren primary with FreeDrama fallback when enabled).
    if (
        not payload.get("forceSearch")
        and url_route != ROUTE_FREEDRAMA
        and not (url_route == ROUTE_DRAMAFREN and settings.reelfren_discovery_primary)
        and await _resolve_from_catalogue(ctx, row)
    ):
        candidates = ctx.job.payload["candidates"]
        if not payload.get("reviewBeforeDownload", True):
            # Every candidate is the same provider id; the order is the preferred languages.
            await _enqueue_download(
                ctx, row.id, candidates[0], _direct_extras(ctx.job, candidates[0])
            )
        return

    timeout = settings.discovery_timeout_seconds
    use_reelfren_for_freedrama = (
        url_route == ROUTE_FREEDRAMA and settings.reelfren_primary_for_freedrama
    )
    use_reelfren_for_general = (
        url_route == ROUTE_DRAMAFREN and settings.reelfren_discovery_primary
    )
    route = (
        ROUTE_REELFREN
        if (url_route == ROUTE_REELFREN or use_reelfren_for_freedrama or use_reelfren_for_general)
        else url_route
    )
    searching = (
        "Searching ReelFren"
        if route == ROUTE_REELFREN
        else ("Resolving FreeDrama source" if route == ROUTE_FREEDRAMA else "Searching Dramafren")
    )
    ctx.job.payload = {**ctx.job.payload, "route": route}
    await ctx.progress(1, searching)

    discover_body: dict[str, Any] = {
        "query": row.title,
        "sourceUrl": row.source_url,
        "languages": payload.get("languages"),
        "jobId": ctx.job.id,
    }
    if route == ROUTE_REELFREN:
        discover_body["route"] = ROUTE_REELFREN
        if use_reelfren_for_freedrama:
            discover_body["providers"] = await _freedrama_reelfren_providers(ctx.session, row)
            await ctx.session.commit()
        elif use_reelfren_for_general:
            ed = provider_edition(row.source_url)
            if ed is not None and ed[0] != "reelfren":
                discover_body["providers"] = [ed[0]]

    result: dict[str, Any] | None = None
    reelfren_fallback_error: str | None = None
    try:
        result = await _run_engine_discover(
            ctx, discover_body, searching_label=searching, timeout=timeout
        )
    except EngineTimeout as exc:
        if use_reelfren_for_freedrama:
            fallback = _freedrama_fallback_candidate(row)
            if fallback is not None:
                result = {
                    "candidates": [fallback],
                    "errors": [{"provider": "reelfren", "language": "*", "error": "timed out; fell back to FreeDrama"}],
                    "timedOut": True,
                }
        elif use_reelfren_for_general:
            reelfren_fallback_error = str(exc.message)
        if result is None and not use_reelfren_for_general:
            ctx.job.payload = {
                **ctx.job.payload,
                "acquisition": {"stage": "search_failed", "candidatesCount": 0, "timedOut": True},
            }
            label_timeout = (
                "ReelFren search timed out"
                if route == ROUTE_REELFREN
                else (
                    "FreeDrama source resolution timed out"
                    if route == ROUTE_FREEDRAMA
                    else "Dramafren search timed out"
                )
            )
            await ctx.progress(100, label_timeout)
            raise
    except AppError as exc:
        if use_reelfren_for_freedrama:
            fallback = _freedrama_fallback_candidate(row)
            if fallback is not None:
                result = {
                    "candidates": [fallback],
                    "errors": [{"provider": "reelfren", "language": "*", "error": f"{exc.message}; fell back to FreeDrama"}],
                    "timedOut": False,
                }
            else:
                raise
        elif use_reelfren_for_general:
            reelfren_fallback_error = str(exc.message)
        else:
            raise

    # General ReelFren primary discovery falls back to Dramafren if ReelFren failed, found
    # nothing, or (in automatic mode) produced no exact provider-id match.
    rf_candidates = (result or {}).get("candidates") or []
    needs_auto_fallback = (
        not payload.get("reviewBeforeDownload", True)
        and not any(isinstance(c, dict) and c.get("idMatch") for c in rf_candidates)
    )
    if use_reelfren_for_general and (result is None or not rf_candidates or needs_auto_fallback or reelfren_fallback_error):
        if not payload.get("forceSearch") and await _resolve_from_catalogue(ctx, row):
            direct_candidates = ctx.job.payload["candidates"]
            if not payload.get("reviewBeforeDownload", True):
                await _enqueue_download(
                    ctx, row.id, direct_candidates[0], _direct_extras(ctx.job, direct_candidates[0])
                )
            return
        await ctx.progress(15, "Searching Dramafren (fallback)")
        route = ROUTE_DRAMAFREN
        ctx.job.payload = {**ctx.job.payload, "route": route}
        result = await _run_engine_discover(
            ctx,
            {
                "query": row.title,
                "sourceUrl": row.source_url,
                "languages": payload.get("languages"),
                "jobId": ctx.job.id,
            },
            searching_label="Searching Dramafren",
            timeout=timeout,
        )

    if result is None:
        raise AppError("REMOTE_IMPORT_FAILED", "Search ended without confirmation", 502)
    candidates = result.get("candidates") or []
    timed_out = bool(result.get("timedOut"))
    if url_route == ROUTE_FREEDRAMA and not use_reelfren_for_freedrama:
        # Only the very title the request names: same FreeDrama id, nothing found by title.
        wanted = provider_edition(row.source_url)
        candidates = [
            c
            for c in candidates
            if isinstance(c, dict)
            and source_route(c.get("url")) == ROUTE_FREEDRAMA
            and provider_edition(c.get("url")) == wanted
        ]
    elif use_reelfren_for_freedrama:
        # Keep ReelFren matches first, and always offer the exact FreeDrama page as fallback.
        wanted = provider_edition(row.source_url)
        filtered = [
            c
            for c in candidates
            if isinstance(c, dict)
            and (
                source_route(c.get("url")) == ROUTE_REELFREN
                or (
                    source_route(c.get("url")) == ROUTE_FREEDRAMA
                    and provider_edition(c.get("url")) == wanted
                )
            )
        ]
        fallback = _freedrama_fallback_candidate(row)
        if fallback is not None and not any(c.get("url") == fallback["url"] for c in filtered):
            filtered.append(fallback)
        candidates = filtered
    stage = "awaiting_review" if candidates else "no_match"
    if (result.get("errors") or timed_out) and not candidates:
        stage = "search_failed"
    acquisition: dict[str, Any] = {"stage": stage, "candidatesCount": len(candidates)}
    if timed_out:
        acquisition["timedOut"] = True
    ctx.job.payload = {
        **ctx.job.payload,
        "candidates": candidates,
        "searchErrors": result.get("errors", []),
        "availableLanguages": result.get("availableLanguages", {}),
        "perLanguageLimit": result.get("perLanguageLimit", 10),
        "acquisition": acquisition,
    }
    if stage == "search_failed":
        errors = result.get("errors") or []
        first = errors[0] if errors else {"provider": "discovery", "error": "timed out"}
        detail = (
            f"{first.get('provider', '?')} / {first.get('language', '?')}: {first.get('error', '')}"
        )
        label = (
            "ReelFren"
            if route == ROUTE_REELFREN
            else ("FreeDrama" if route == ROUTE_FREEDRAMA else "Dramafren")
        )
        await ctx.progress(100, f"{label} search failed")
        raise AppError("REMOTE_IMPORT_FAILED", f"{label} search failed ({detail[:350]})", 502)
    if candidates and timed_out:
        await ctx.progress(100, "Search time limit reached; review partial results")
    else:
        await ctx.progress(
            100, "Review source results" if candidates else "No verified source found"
        )
    # Never infer identity from a translated title. Automatic mode requires exactly one
    # matching provider-published id in the first available preferred language.
    if not payload.get("reviewBeforeDownload", True):
        for language in payload.get("languages", ["es", "en"]):
            exact = [
                c
                for c in candidates
                if c.get("idMatch")
                and (
                    c.get("language", "").lower() == language.lower()
                    or (
                        "-" not in language
                        and c.get("language", "").lower().split("-")[0] == language.lower()
                    )
                )
            ]
            if len(exact) == 1:
                await _enqueue_download(ctx, row.id, exact[0])
                break


async def _enqueue_download(
    ctx: JobContext,
    request_id: str,
    candidate: dict[str, Any],
    extras: dict[str, Any] | None = None,
) -> None:
    row = await ctx.session.get(SeriesRequest, request_id, populate_existing=True)
    if row is None or row.status != RequestStatus.APPROVED:
        raise JobCanceled
    job = await enqueue(
        ctx.session,
        JobType.DOWNLOAD_SERIES,
        {
            "requestId": row.id,
            "title": row.title,
            "url": validate_source(candidate["url"]),
            "provider": candidate.get("provider"),
            "language": candidate.get("language"),
            "route": source_route(candidate["url"]),
            **(extras or {}),
            "acquisition": {"stage": "queued"},
        },
        created_by_id=ctx.job.created_by_id,
    )
    job.max_attempts = 1
    await ctx.session.commit()
