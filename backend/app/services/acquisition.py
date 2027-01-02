"""Download into a separate mount, then publish complete files without replacing data."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import AppError
from app.models import (
    Job,
    JobStatus,
    JobType,
    LogLevel,
    RequestStatus,
    Series,
    SeriesRequest,
)
from app.workers.queue import JobCanceled, JobContext

PROVIDERS = {
    "reelshort",
    "dramabox",
    "goodshort",
    "dramawave",
    "netshort",
    "shortmax",
    "flickreels",
    "radreel",
    "stardusttv",
}
SOURCE_HOSTS = {"dramafren.org", "www.dramafren.org"} | {f"{p}.dramafren.org" for p in PROVIDERS}

# FreeDrama hosts BlinkDrama and Melolo. It is a route only for a title whose own source URL is
# a freedrama.ai show page; a Dramafren provider never goes there. Keep in step with
# `parseFreedramaUrl` in `downloader/src/discovery.js`.
FREEDRAMA_HOSTS = frozenset({"freedrama.ai", "www.freedrama.ai"})
FREEDRAMA_SHOW_PATH = re.compile(
    r"/([a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?)/show/([a-z0-9]+(?:-[a-z0-9]+)*)-([0-9a-f]{8})"
    r"(?:/([1-9][0-9]{0,4}))?/?"
)
ROUTE_FREEDRAMA = "freedrama"
ROUTE_DRAMAFREN = "dramafren"


def freedrama_show(url: str | None) -> tuple[str, str, str] | None:
    """`(lang, slug, id8)` for an HTTPS freedrama.ai show URL, else None.

    `https://freedrama.ai/{lang}/show/{slug}-{id8}[/{n}]` only: no other path on the host (its
    `/api/`, `/media/`, `/u/`, `/c/` are robots-disallowed and none is a show), no query or
    fragment, no credentials, no port but 443. `id8` is the series UUID's first eight hex
    digits and is the identity; the slug is decoration.
    """
    if not url:
        return None
    try:
        parsed = urlsplit(url.strip())
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "") not in FREEDRAMA_HOSTS
        or parsed.username
        or parsed.password
        or port not in {None, 443}
        or parsed.query
        or parsed.fragment
        or "?" in url
        or "#" in url
    ):
        return None
    found = FREEDRAMA_SHOW_PATH.fullmatch(parsed.path)
    if not found:
        return None
    return found.group(1).lower(), found.group(2), found.group(3)


def source_route(url: str | None) -> str:
    """Which engine path acquires `url`: FreeDrama for its show pages, Dramafren otherwise."""
    return ROUTE_FREEDRAMA if freedrama_show(url) else ROUTE_DRAMAFREN


def validate_source(url: str) -> str:
    try:
        parsed = urlsplit(url.strip())
        port = parsed.port
    except ValueError as exc:
        raise AppError("URL_NOT_ALLOWED", "Invalid watch URL", 400) from exc
    if (parsed.hostname or "") in FREEDRAMA_HOSTS:
        if freedrama_show(url) is None:
            raise AppError("URL_NOT_ALLOWED", "Use an HTTPS freedrama.ai show URL", 400)
        return url.strip()
    if (
        parsed.scheme != "https"
        or parsed.hostname not in SOURCE_HOSTS
        or parsed.username
        or parsed.password
        or port not in {None, 443}
    ):
        raise AppError("URL_NOT_ALLOWED", "Use an HTTPS dramafren.org watch URL", 400)
    return url.strip()


# What the download engine says when it does not know. Keep in step with the `|| 'und'`
# fallbacks in `downloader/src/discovery.js`.
UNKNOWN_LANGUAGES = frozenset({"und"})


def _language_tag(value: object) -> str | None:
    """A language tag, lowercased with `-` separators: `PT_br` is `pt-br`, `ES` is `es`.

    The primary subtag must look like one, or the value names nothing. Subtags after it are
    kept only if all of them are well formed; otherwise the bare language is what was said.

    `und` (ISO 639 "undetermined", in any case, with or without subtags) names nothing. It is
    the placeholder `downloader/src/discovery.js` writes when neither the link nor the page
    states a language, and the only such marker it emits; it must read as unknown, not as a
    language that then disagrees with every real one.
    """
    if not isinstance(value, str):
        return None
    tag = value.strip().lower().replace("_", "-")
    primary, _, rest = tag.partition("-")
    if not re.fullmatch(r"[a-z]{2,3}", primary) or primary in UNKNOWN_LANGUAGES:
        return None
    if rest and re.fullmatch(r"[a-z0-9]{1,8}(-[a-z0-9]{1,8})*", rest):
        return tag
    return primary


def _answers_language(wanted: str, downloaded: str | None) -> bool:
    """Whether a download in `downloaded` is the edition somebody who named `wanted` asked for.

    Different languages never agree, and an unknown download answers nobody who named one. A
    bare language on either side agrees with any region of it (`pt` and `pt-br`). Two tags
    that both name a region or variant must be the same tag: `es-es` is not `es-419`.
    """
    if downloaded is None:
        return False
    if wanted.partition("-")[0] != downloaded.partition("-")[0]:
        return False
    if "-" in wanted and "-" in downloaded:
        return wanted == downloaded
    return True


def explicit_language(url: str | None) -> str | None:
    """The language edition a watch URL names outright, as a normalized tag (`es`, `pt-br`).

    A `lang` or `language` query parameter counts (`lang` first). So does the locale segment of
    a FreeDrama show URL (`https://freedrama.ai/en/show/...` is `en`): that site publishes each
    language edition under its own path prefix and never as a parameter, and `freedrama_show`
    accepts only that exact shape. A URL that says nothing returns None: the absence of a
    language is not a claim about one, and nothing is guessed from any other host's path, the
    host itself or the title.
    """
    if not url:
        return None
    try:
        query = parse_qs(urlsplit(url.strip()).query)
    except ValueError:
        return None
    named = {key.lower(): values for key, values in query.items()}
    for key in ("lang", "language"):
        for value in named.get(key, []):
            found = _language_tag(value)
            if found:
                return found
    show = freedrama_show(url)
    if show:
        return _language_tag(show[0])
    return None


# Platform hosts that do not carry the provider's own name. Keep in step with `sourceProvider`
# in `downloader/src/discovery.js`.
PROVIDER_HOST_ALIASES = {"mydramawave.com": "dramawave"}

# The id-only watch pages the catalogue emits (`WATCH_URL_TEMPLATE` and NetShort's
# `watch_url_for` in `catalogue/app/sources/`), on the platform's own host. The whole final
# segment must be the provider's id in the provider's own id shape. GoodShort is absent on
# purpose: its page is `/drama/{slug}-{id}`, and a slug is never read.
PROVIDER_WATCH_PATHS = {
    "reelshort": re.compile(r"/movie/([0-9a-f]{24})/?", re.I),
    "dramabox": re.compile(r"/drama/(\d{6,25})/?"),
    "netshort": re.compile(r"(?:/[a-z]{2})?/full-episodes/(\d{15,25})/?"),
}


def provider_edition(url: str | None) -> tuple[str, str] | None:
    """The provider and the provider's own id a URL names, or None when either is unstated.

    The provider comes from the host alone, by the same mapping as `sourceProvider` in
    `downloader/src/discovery.js`: `<provider>.dramafren.org`, the platform's own
    `<provider>.com` or any subdomain of it, and the aliases in `PROVIDER_HOST_ALIASES`
    (`mydramawave.com` is DramaWave). The id is read from an explicit `id`, `bookId` or
    `book_id` query parameter, else from the catalogue's canonical id-only watch path on the
    platform's own host (`PROVIDER_WATCH_PATHS`: `reelshort.com/movie/{id}`,
    `dramabox.com/drama/{id}`, `netshort.com[/{locale}]/full-episodes/{id}`). No other path is
    used: platform pages often end in a slug that merely contains the id, and a guess there
    would report a conflict between two links to the same show.

    A freedrama.ai show URL (BlinkDrama, Melolo) is `("freedrama", id8)`: the eight hex digits
    its `/show/{slug}-{id8}` path ends in, which the site itself resolves by, whatever the slug.
    """
    if not url:
        return None
    show = freedrama_show(url)
    if show is not None:
        # FreeDrama's own id: the series UUID prefix every show URL ends in.
        return ROUTE_FREEDRAMA, show[2]
    try:
        parsed = urlsplit(url.strip())
        host = (parsed.hostname or "").lower()
    except ValueError:
        return None
    provider = next(
        (
            name
            for alias, name in PROVIDER_HOST_ALIASES.items()
            if host == alias or host.endswith(f".{alias}")
        ),
        None,
    ) or next(
        (
            p
            for p in PROVIDERS
            if host in {f"{p}.dramafren.org", f"{p}.com"} or host.endswith(f".{p}.com")
        ),
        None,
    )
    if provider is None:
        return None
    params = parse_qs(parsed.query)
    for key in ("id", "bookId", "book_id"):
        value = next((v.strip() for v in params.get(key, []) if v.strip()), None)
        if value:
            return provider, value
    watch_path = PROVIDER_WATCH_PATHS.get(provider)
    if watch_path and (host == f"{provider}.com" or host.endswith(f".{provider}.com")):
        found = watch_path.fullmatch(parsed.path)
        if found:
            return provider, found.group(1).lower()
    return None


def _digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def publish_download(source: Path, library: Path, job_id: str) -> str:
    """Copy from staging across filesystems; link the completed copy atomically, never replace.

    Each job owns a new folder. Retrying that same job accepts only byte-identical files.
    Staging is retained, including resumable partials and original sidecars.
    """
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise ValueError("Invalid job identifier")
    if source.is_symlink() or not source.is_dir() or not library.is_dir():
        raise ValueError("Staging and library mounts must be present")
    # Never merge an acquisition into a pre-existing series on title similarity.
    name = f"{source.name[:100]} [download-{job_id}]"
    target = library / name
    target.mkdir(exist_ok=True)
    if target.is_symlink() or target.resolve().parent != library.resolve():
        raise ValueError("Unsafe destination")
    files = sorted(source.iterdir())
    videos = [p for p in files if p.suffix.lower() in {".mp4", ".mkv", ".ts", ".webm"}]
    if not videos:
        raise ValueError("No completed video files to publish")
    for item in files:
        if item.is_symlink():
            raise ValueError("Symlinks are not accepted in downloads")
        if not item.is_file() or item.suffix.lower() not in {
            ".mp4",
            ".mkv",
            ".ts",
            ".webm",
            ".srt",
            ".vtt",
            ".ass",
        }:
            continue
        dest = target / item.name
        if dest.exists() or dest.is_symlink():
            if dest.is_symlink() or not dest.is_file() or _digest(dest) != _digest(item):
                raise FileExistsError(f"Existing file differs: {dest.name}")
            continue
        # Temporary copy lives on the destination filesystem even if staging does not.
        fd, tmp = tempfile.mkstemp(prefix=".publish-", suffix=".part", dir=target)
        try:
            with os.fdopen(fd, "wb") as out, item.open("rb") as incoming:
                shutil.copyfileobj(incoming, out, 1024 * 1024)
                out.flush()
                os.fsync(out.fileno())
            os.chmod(tmp, 0o644)
            os.link(tmp, dest)  # Atomic publication with O_EXCL semantics.
        finally:
            Path(tmp).unlink(missing_ok=True)
    return name


_ENGINE_FAILURES = {
    "provider_access": "Provider access was blocked or its browser challenge did not finish",
    "timeout": "Provider operation timed out",
    "no_playable_episodes": "The provider page did not expose playable episodes",
    "extraction_failed": "Could not extract episode links",
    "transfer_failed": "Could not transfer episodes",
    # FreeDrama (BlinkDrama, Melolo). Never a different episode saved in a locked one's place.
    "login_required": (
        "FreeDrama needs a signed-in account for locked episodes; sign in with Google in the "
        "downloader's FreeDrama Chrome profile (downloader/scripts/freedrama-login.sh), then retry"
    ),
    "locked": (
        "FreeDrama keeps this episode locked even for the signed-in account; nothing was saved "
        "in its place"
    ),
    "unavailable": "FreeDrama did not start playback for this episode; retry later",
}


def _engine_failure(event: dict[str, Any]) -> str:
    phase = {"extracting": "Extraction", "downloading": "Download"}.get(
        str(event.get("phase")), "Source operation"
    )
    reason = event.get("reason")
    status = event.get("httpStatus")
    if reason == "provider_http" and type(status) is int and 400 <= status <= 599:
        return f"{phase}: provider returned HTTP {status}"
    detail = _ENGINE_FAILURES.get(str(reason))
    episode = event.get("episode")
    if detail and reason in {"login_required", "locked", "unavailable"}:
        where = f" (episode {episode})" if type(episode) is int and 0 < episode < 100000 else ""
        return f"{phase}{where}: {detail}"
    return f"{phase}: {detail}" if detail else "Source operation failed; retry available"


async def engine_events(
    ctx: JobContext,
    operation: str,
    body: dict[str, Any],
) -> AsyncIterator[dict[str, Any]]:
    settings = get_settings()
    if not settings.downloader_key:
        raise AppError("SOURCE_NOT_CONFIGURED", "Download engine is not configured", 409)
    async with httpx.AsyncClient(timeout=httpx.Timeout(60, read=60)) as client:
        async with client.stream(
            "POST",
            f"{settings.downloader_url.rstrip('/')}/api/{operation}",
            headers={"X-Worker-Key": settings.downloader_key},
            json=body,
        ) as response:
            if response.status_code != 200:
                raise AppError("REMOTE_IMPORT_FAILED", "Download engine refused the operation", 502)
            async for line in response.aiter_lines():
                if ctx.cancelled():
                    raise JobCanceled
                if not line.startswith("data: "):
                    continue
                event = json.loads(line[6:])
                if event.get("kind") == "error":
                    raise AppError(
                        "REMOTE_IMPORT_FAILED", _engine_failure(event), 502
                    )
                yield event


async def fulfil_matching_requests(
    session: AsyncSession,
    *,
    series_id: str,
    url: str,
    origin: SeriesRequest | None,
    resolved_by: str | None,
    language: str | None = None,
) -> list[str]:
    """Close every other open request the import just answered. Returns the ids that moved.

    A download is started for one request, but several members can have asked for the same
    title, each with a row of their own. Those rows share the originating request's
    `dedupe_key`, and until this ran they stayed open after the files had landed.

    Identity is exact, never similarity. Two things qualify a row:

    * the same `dedupe_key` as the request the job was started for, or
    * a `source_url` equal to the URL that was downloaded — the only tie a manual download,
      which has no originating request, can offer. That URL names one provider edition in one
      language, so equality cannot cross a translated title.

    A shared `dedupe_key` does not cross an explicit language edition. When a duplicate's own
    `source_url` names a language, the download must be known to be in that language (from its
    URL, else `language` from the job payload) for the row to close: somebody asked for the
    Portuguese edition, and neither the Spanish one nor one of unknown language answers them.
    Tags are normalized (`es_419` is `es-419`). A bare language agrees with any region of it, so
    `pt-BR` and `pt` agree; two tags that both name a region or variant must be equal, so a
    request for `es-ES` is not closed by an `es-419` download. A duplicate that names no
    language is decided by the key alone.

    A `title:` key is only a normalized name and year, so two different shows can share one.
    When the originating request and a duplicate both carry a `source_url` and those differ,
    the title key is not trusted and the row stays open. If either has no URL, or they are
    equal, the key decides. Keys built on an external id are not subject to this.

    No key, title or external id, crosses two provider ids. When the duplicate's `source_url`
    and the downloaded URL both name a provider and its id (`provider_edition`) and those
    differ, the row stays open, whether or not the originating request carries a URL of its
    own: the row asked for one provider edition and another was imported. If either side does
    not name one, the rules above decide, so a duplicate with no URL closes on the key alone.

    A duplicate an admin already confirmed a download for keeps that edition. Its queued or
    running `download_series` job says what was chosen. Every language stated for the row is a
    constraint of its own: the one its `source_url` names, the one the job's URL names, and the
    job's payload `language`. The import must answer each of them under the same language
    rule, so a generic `es` on the link does not let an `es-ES` import close a row whose
    confirmed download is `es-419`. This holds when the job's URL is exactly the imported URL
    too: equal URLs do not override a payload `language` the import cannot answer, including
    when the import's own language is unknown.

    That job's URL must also be the imported edition. Unless it equals the imported URL, both
    must name the same provider and id (`provider_edition`); another provider, another id, or
    an id that cannot be read on either side (two watch paths on one host) leaves the row open
    for its own download to answer.

    A duplicate with no confirmed download may still carry the languages an admin chose when
    approving it: the `languages` list on its newest queued, running or succeeded
    `find_source` job. When the import's language is known and answers none of them (same
    language rule), the row stays open for its own search. An unknown import language, or a
    missing or empty list, changes nothing.

    The key rules above (not these confirmed-download rules) do not apply to a row whose
    `source_url` is exactly the downloaded URL: that is the same edition by the link itself.

    The shared key is only trusted while the import is the edition the originating request
    asked for. In review an admin can confirm a different show than the one the request
    linked. When the originating request's `source_url` and the imported URL both name a
    provider and its id (`provider_edition`) and those differ, no row closes on the key:
    only rows whose own `source_url` is exactly the imported URL do, still subject to the
    confirmed-download and language rules. If either side names no edition, the key stands.

    A catalogue id is deliberately not used: a request does not store one as a column, and the
    title tier of `dedupe_key` is a normalized name that says nothing about which series a
    manual download produced.

    Only `pending` and `approved` rows move. The status is repeated in each UPDATE's WHERE, so
    a row an admin declined or fulfilled while the import was running keeps their answer, and
    only a row that really transitioned here is announced — the same rule as the admin route.
    The mails go out after the batch commits, one await at a time, so each row is read again
    first: one an admin reopened or declined in that gap is no longer this fulfilment's news.
    """
    from app.services import requests as requests_service
    from app.services.request_acquisition import clear_cached_searches
    from app.utils.time import as_aware, utcnow

    open_states = [RequestStatus.PENDING, RequestStatus.APPROVED]
    downloaded_edition = provider_edition(url)
    same = [SeriesRequest.source_url == url]
    query = select(SeriesRequest.id, SeriesRequest.source_url, SeriesRequest.dedupe_key).where(
        SeriesRequest.status.in_(open_states)
    )
    origin_key: str | None = None
    origin_url: str | None = None
    if origin is not None:
        origin_key, origin_url = origin.dedupe_key, origin.source_url
        origin_edition = provider_edition(origin_url)
        if origin_edition and downloaded_edition and origin_edition != downloaded_edition:
            # Another show than the one this request linked was imported: its key says
            # nothing about who else the import answers. Only the exact link still does.
            origin_key = None
        else:
            same.append(SeriesRequest.dedupe_key == origin_key)
        query = query.where(SeriesRequest.id != origin.id)
    candidates = (
        await session.execute(
            query.where(or_(*same)).order_by(SeriesRequest.created_at, SeriesRequest.id)
        )
    ).all()
    downloaded = explicit_language(url) or _language_tag(language)
    # The edition an admin already confirmed for a duplicate: its newest pending download.
    confirmed: dict[str, Job] = {}
    wanted_ids = {row[0] for row in candidates}
    if wanted_ids:
        pending = await session.scalars(
            select(Job)
            .where(
                Job.type == JobType.DOWNLOAD_SERIES,
                Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]),
            )
            .order_by(Job.created_at.desc(), Job.id.desc())
        )
        for job in pending:
            owner = (job.payload or {}).get("requestId")
            if isinstance(owner, str) and owner in wanted_ids:
                confirmed.setdefault(owner, job)
    # The languages chosen at approval for a duplicate nobody confirmed a download for yet.
    searched: dict[str, list[str]] = {}
    if downloaded and wanted_ids - confirmed.keys():
        searches = await session.scalars(
            select(Job)
            .where(
                Job.type == JobType.FIND_SOURCE,
                Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.SUCCEEDED]),
            )
            .order_by(Job.created_at.desc(), Job.id.desc())
        )
        for job in searches:
            owner = (job.payload or {}).get("requestId")
            if isinstance(owner, str) and owner in wanted_ids and owner not in searched:
                listed = (job.payload or {}).get("languages")
                searched[owner] = [
                    tag
                    for tag in map(_language_tag, listed if isinstance(listed, list) else [])
                    if tag
                ]
    # One stamp for the batch: it is what identifies this fulfilment when announcing below.
    stamp = utcnow()
    moved: list[str] = []
    for request_id, wanted_url, wanted_key in candidates:
        job_payload = confirmed[request_id].payload or {} if request_id in confirmed else {}
        raw_job_url = job_payload.get("url")
        job_url = raw_job_url.strip() if isinstance(raw_job_url, str) else None
        if job_url and job_url != url:
            job_edition = provider_edition(job_url)
            if job_edition is None or job_edition != downloaded_edition:
                # Its own download is for another edition, or for one that cannot be shown to
                # be this one (two watch paths on one host, no id): that download answers it.
                continue
        # Every stated language is checked whether or not the URLs are equal. A language a URL
        # names agrees with itself, so equal URLs only matter for the job's payload language.
        stated = (
            explicit_language(wanted_url),
            explicit_language(job_url),
            _language_tag(job_payload.get("language")),
        )
        if any(w and not _answers_language(w, downloaded) for w in stated):
            # Also the case when the download's own language could not be established.
            continue
        approved = searched.get(request_id) if request_id not in confirmed else None
        if approved and not any(_answers_language(w, downloaded) for w in approved):
            # Approved for other languages only; its own search is what answers it.
            continue
        if wanted_url != url:
            # Matched by the shared key, not by the link itself.
            wanted_edition = provider_edition(wanted_url)
            if wanted_edition and downloaded_edition and wanted_edition != downloaded_edition:
                # Whatever the key is built on, this row asked for another provider edition.
                continue
            if (
                origin_key is not None
                and wanted_key == origin_key
                and origin_key.startswith("title:")
                and origin_url
                and wanted_url
                and origin_url != wanted_url
            ):
                continue
        changed = await session.scalar(
            update(SeriesRequest)
            .where(SeriesRequest.id == request_id, SeriesRequest.status.in_(open_states))
            .values(
                series_id=series_id,
                status=RequestStatus.FULFILLED,
                resolved_at=stamp,
                resolved_by_user_id=resolved_by,
                seen_at=None,
            )
            .returning(SeriesRequest.id)
        )
        if changed:
            moved.append(request_id)
            # A search cached for a row that is now answered must not come back on a reopen.
            await clear_cached_searches(session, request_id)
    await session.commit()
    for request_id in moved:
        row = await session.get(SeriesRequest, request_id, populate_existing=True)
        if (
            row is not None
            and row.status == RequestStatus.FULFILLED
            and row.series_id == series_id
            and as_aware(row.resolved_at) == stamp
        ):
            # Looked up at call time so the announcement stays a single seam.
            await requests_service._announce_ready(session, row)
    return moved


async def handle_download_series(ctx: JobContext) -> None:
    settings = get_settings()
    if not settings.downloader_key:
        raise AppError("SOURCE_NOT_CONFIGURED", "Download engine is not configured", 409)
    payload = ctx.job.payload or {}
    url = validate_source(str(payload.get("url") or ""))
    # Never trust a client-supplied filesystem path or the engine's absolute folder path.
    job_id = ctx.job.id
    if payload.get("requestId"):
        # A duplicate of this request may have been fulfilled by somebody else's download while
        # this job sat in the queue. Stop before the transfer, not after it: the same check
        # further down only runs once every episode is already in staging.
        waiting = await ctx.session.get(SeriesRequest, payload["requestId"], populate_existing=True)
        still_wanted = waiting is not None and waiting.status == RequestStatus.APPROVED
        await ctx.session.commit()
        if not still_wanted:
            raise JobCanceled
    await ctx.progress(1, "Extracting episodes")
    done: dict[str, Any] | None = None
    async for event in engine_events(ctx, "acquire", {"url": url, "jobId": job_id}):
        if event.get("kind") == "complete":
            done = event
        else:
            previous = ctx.job.payload.get("acquisition", {})
            details = {
                **previous,
                **{k: v for k, v in event.items() if k not in {"kind", "message"}},
            }
            details["stage"] = "downloading" if event.get("episodesTotal") else "extracting"
            ctx.job.payload = {**ctx.job.payload, "acquisition": details}
            total = max(1, int(details.get("episodesTotal") or 1))
            completed = int(details.get("episodesCompleted") or 0)
            fraction = (
                float(details.get("currentEpisodePercent") or 0) / 100
                if event.get("stage") not in {"episode_done", "episode_skipped", "all_done"}
                else 0
            )
            await ctx.progress(
                min(85, 5 + 80 * (completed + min(fraction, 0.99)) / total),
                str(event.get("message") or "Downloading episodes")[:500],
            )
    if done is None or not done.get("cleanTitle"):
        raise AppError("REMOTE_IMPORT_FAILED", "Download ended without confirmation", 502)
    title = str(done["cleanTitle"])
    if title in {".", ".."} or Path(title).name != title or "\\" in title:
        raise ValueError("Unsafe download folder")
    if int(done.get("failedCount") or 0) or not int(done.get("downloadedCount") or 0):
        raise AppError("REMOTE_IMPORT_FAILED", "Some episodes failed; retry to resume", 502)
    source = settings.download_staging_root / job_id / title
    root = settings.download_staging_root.resolve()
    if not source.resolve().is_relative_to(root) or (root / job_id).is_symlink():
        raise ValueError("Staged folder escapes its mount")
    if ctx.cancelled():
        raise JobCanceled
    request = None
    if payload.get("requestId"):
        request = await ctx.session.get(SeriesRequest, payload["requestId"], populate_existing=True)
        if request is None or request.status != RequestStatus.APPROVED:
            raise JobCanceled
        await ctx.session.commit()
    ctx.job.payload = {
        **ctx.job.payload,
        "acquisition": {
            **ctx.job.payload.get("acquisition", {}),
            "stage": "importing",
            "episodesCompleted": int(done.get("downloadedCount") or 0),
            "episodesTotal": int(done.get("episodesTotal") or done.get("downloadedCount") or 0),
        },
    }
    await ctx.progress(88, "Publishing completed files")
    folder = await asyncio.to_thread(publish_download, source, settings.library_root, job_id)
    from app.services.scanner.scan import scan_library

    report = await scan_library(ctx.session, path=folder, incremental=False)
    if report.errors:
        raise AppError("REMOTE_IMPORT_FAILED", "Files published; library scan needs retry", 502)
    series = await ctx.session.scalar(select(Series).where(Series.library_path == folder))
    if series is None:
        raise AppError("REMOTE_IMPORT_FAILED", "Files published but no series indexed", 502)
    metadata_id = payload.get("titleId")
    if metadata_id is None and request is not None:
        from app.services import dramadex

        # Bind only by the original platform-published id, never by title similarity.
        original = urlsplit(request.source_url or "")
        provider = next(
            (
                p
                for p in PROVIDERS
                if original.hostname in {f"{p}.com", f"www.{p}.com", f"{p}.dramafren.org"}
            ),
            None,
        )
        params = parse_qs(original.query)
        external_id = next(
            (params[k][0] for k in ("id", "bookId", "book_id") if params.get(k)), None
        )
        external_id = external_id or original.path.rstrip("/").rsplit("/", 1)[-1]
        client = await dramadex.try_client(ctx.session)
        await ctx.session.commit()
        if client and provider and external_id:
            try:
                page = await client.search(request.title, limit=20)
                exact = {
                    t.id
                    for t in page.items
                    if any(s.key == provider and s.external_id == external_id for s in t.studios)
                }
                if len(exact) == 1:
                    metadata_id = exact.pop()
            except AppError:
                metadata_id = None
    if metadata_id is not None:
        from app.services.dramadex import refresh_series

        series.dramadex_id = int(metadata_id)
        await ctx.session.commit()
        await refresh_series(ctx.session, series.id)
    await ctx.session.commit()
    await ctx.log(LogLevel.INFO, f"Imported {folder}; staging retained for recovery")
    if payload.get("requestId"):
        from app.services.request_acquisition import clear_cached_searches
        from app.services.requests import _announce_ready
        from app.utils.time import utcnow

        await clear_cached_searches(ctx.session, payload["requestId"])
        request = await ctx.session.get(SeriesRequest, payload["requestId"], populate_existing=True)
        if request is not None and request.status == RequestStatus.APPROVED:
            changed = await ctx.session.scalar(
                update(SeriesRequest)
                .where(
                    SeriesRequest.id == request.id,
                    SeriesRequest.status == RequestStatus.APPROVED,
                )
                .values(
                    series_id=series.id,
                    status=RequestStatus.FULFILLED,
                    resolved_at=utcnow(),
                    resolved_by_user_id=ctx.job.created_by_id,
                    seen_at=None,
                )
                .returning(SeriesRequest.id)
            )
            await ctx.session.commit()
            if changed:
                await ctx.session.refresh(request)
                await _announce_ready(ctx.session, request)
    await fulfil_matching_requests(
        ctx.session,
        series_id=series.id,
        url=url,
        origin=request,
        resolved_by=ctx.job.created_by_id,
        language=payload.get("language"),
    )
    ctx.job.series_id = series.id
    ctx.job.payload = {
        **ctx.job.payload,
        "acquisition": {
            **ctx.job.payload.get("acquisition", {}),
            "stage": "complete",
        },
    }
    await ctx.progress(100, "Download imported into library")
