"""ReelFren, the aggregator that hosts several providers' catalogues.

Not an adapter on its own and deliberately absent from `registry.ADAPTERS`:
ReelFren is a storefront, not a studio. Each provider it carries lives in its
own namespace (`/drama/<provider>/<id>`, `/sitemaps/<provider>-<lang>-N.xml`),
and a registered adapter is one thin module that binds a `ReelFrenProvider` to
module-level names -- see `app/sources/reelygo.py`, the first. A sibling
provider is another such module plus a registry row; nothing here should need
to change for it.

Site facts, measured 2026-12-22 from a real browser:

  * **Cloudflare challenges every plain HTTP client.** curl and httpx get HTTP
    403 with the "Just a moment..." interstitial on every reelfren.net URL,
    from this network and others; only a real browser passed. Adapters built
    on this module therefore set `USES_FLARESOLVERR`: the Fetcher and
    RobotsCache obtain a `cf_clearance` cookie from FlareSolverr (solved
    against `/robots.txt`, never against XML) and replay it with the exact
    User-Agent it was issued to -- see `app/fetch/flaresolverr.py`. Without
    `DRAMADEX_FLARESOLVERR_URL` the run refuses to start. If clearance stops
    working, `classify` still reports 403, and a 200 that is really the
    interstitial, as `Verdict.CHALLENGE`, so a blocked run shows up as
    challenged (and trips the breaker) instead of parsing as an empty
    catalogue. `discover` raises `SitemapUnavailable` when no sitemap could be
    read, so even an INCREMENTAL run -- where zero refs is normally a legitimate
    "nothing new" -- fails loudly rather than finishing green.
  * **`robots.txt` is `Allow: /` plus `Disallow: /api/`.** `/api/home` and
    `/api/explore` exist and would be convenient; they are out of bounds. Only
    the sitemaps and the detail pages are used.
  * **Discovery is the sitemap index.** `/sitemap.xml` lists one child per
    provider per language (`reelygo-en-1.xml`: 2,644 URLs; `reelygo-es-1.xml`:
    422). Only `<loc>` is read. Each `<url>` also carries `xhtml:link`
    alternates, which point at OTHER languages' pages and must not be taken
    as members of this language's catalogue.
  * **The numeric id is the identity; the slug is decoration.** `<loc>` is
    `/drama/<provider>/<id>-<slug>`, and 16 English entries have no slug at
    all. `/drama/reelygo/10950` and `/drama/reelygo/10950-x?lang=en` both
    answer 200 with canonical `/drama/reelygo/10950`, so `external_id` is the
    bare id and a retitle cannot mint a second record.
  * **Detail pages are Next.js (App Router), server-rendered.** Two
    `ld+json` blocks -- `WebSite` and `TVSeries` -- so the series is picked by
    `@type`, never by position. The RSC flight additionally carries
    `"detail":{id, provider, title, cover, intro, episodes, videos:[...]}`,
    where `len(videos) == episodes`; that is where episode rows come from.
  * **No cast, no genres, no per-title rating, no date.** None are published,
    so none are recorded. `videos[].duration` is 0 on every row seen and its
    unit is unknown, so it is not stored; `available` means "playable on the
    aggregator", not free, so `is_free` stays unset. No video or playback URL is
    ever kept.
  * **Posters are proxied.** `image` is
    `https://go.nunodrama.my.id/p/<channel>/<hash>.<base64url(original)>`,
    which 302s to the original. The fetcher follows redirects, so it would
    work as given, but the original (`https://hwfreepubcf.titianpte.net/...`,
    200 image/jpeg) is recoverable from the suffix and is preferred: it takes a
    third-party hop out of every poster fetch. Anything that does not decode to
    an https URL is kept exactly as published.
  * **A language sitemap does not guarantee the language.** Some ids listed in
    the English sitemap serve a non-English title even with `?lang=en` --
    10950 is Japanese ("四十路の恋、修理屋の夫で実はドン(吹き替え)"). `lang` records
    what the page labels itself (the flight's `"lang"`, else the `?lang=` that
    was requested), exactly as other adapters record the source's own label.
    There is deliberately no script or language detection.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import ClassVar
from urllib.parse import parse_qs, urlsplit

from app.fetch.types import RawDoc, Verdict
from app.sources.base import Ctx, EpisodeRecord, Mode, Ref, SourceRecord

log = logging.getLogger(__name__)

BASE_URL = "https://reelfren.net"
HOSTS = frozenset({"reelfren.net", "www.reelfren.net"})
SITEMAP_INDEX = "/sitemap.xml"

#: Every plain client is challenged by Cloudflare; clear through FlareSolverr.
#: Scoped to the aggregator's own hosts, so poster CDNs are fetched plainly.
USES_FLARESOLVERR = True
FLARESOLVERR_HOSTS = HOSTS

#: Robots-disallowed. `/api/` is the site's own JSON API.
FORBIDDEN_PATHS = ("/api/",)

_LD_JSON = re.compile(
    r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S | re.I
)
#: One RSC flight chunk. Next.js writes them with JSON.stringify, so each
#: captured literal decodes with `json.loads`.
_FLIGHT = re.compile(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', re.S)
_DETAIL_KEY = re.compile(r'"detail"\s*:\s*\{')
_LANG_AFTER = re.compile(r'\s*,\s*"lang"\s*:\s*"([A-Za-z]{2,3}(?:[-_][A-Za-z0-9]+)*)"')
#: `<loc>` only -- `xhtml:link href=` alternates never match this.
_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")
_PROXY_PATH = re.compile(r"^/p/[^/]+/[0-9A-Za-z]+\.([A-Za-z0-9_-]{8,})$")


class NoStructuredData(RuntimeError):
    pass


class DetailUnavailable(RuntimeError):
    """A detail fetch did not return an OK response; quarantined, not parsed."""


class SitemapUnavailable(RuntimeError):
    """No provider sitemap could be read: discovery is blind, not finished."""


# --- classification ----------------------------------------------------------


def _is_interstitial(body: bytes) -> bool:
    """Cloudflare's "Just a moment..." page, served with a 200.

    `challenge-platform` alone is NOT proof: Cloudflare also injects a
    `/cdn-cgi/challenge-platform/scripts/jsd/` beacon into healthy pages. It
    counts only when the content we came for is absent. `_cf_chl_opt` and the
    interstitial's title appear on the challenge page and nowhere else.
    """
    if b"_cf_chl_opt" in body or b"<title>Just a moment" in body:
        return True
    if b"challenge-platform" in body:
        has_content = (
            b"application/ld+json" in body
            or b"<urlset" in body
            or b"<sitemapindex" in body
        )
        return not has_content
    return False


def classify(doc: RawDoc) -> Verdict:
    """Status first, then the 200-that-is-really-a-challenge.

    Every reelfren.net response to a non-browser client measured so far is a
    403 interstitial, so CHALLENGE is the expected verdict until that changes.
    """
    if doc.status == 404:
        return Verdict.NOT_FOUND
    if doc.status == 429:
        return Verdict.RATE_LIMITED
    if doc.status in (401, 403, 503):
        return Verdict.CHALLENGE
    if doc.status >= 400 or doc.status == 0:
        return Verdict.ERROR
    if not doc.body:
        return Verdict.EMPTY
    if _is_interstitial(doc.body):
        return Verdict.CHALLENGE

    ctype = doc.header("content-type") or ""
    if "xml" in ctype or urlsplit(doc.url).path.endswith(".xml"):
        if b"<urlset" in doc.body or b"<sitemapindex" in doc.body:
            return Verdict.OK
        return Verdict.EMPTY

    # Every HTML page we consume is a detail page carrying ld+json, or at
    # least the RSC flight's `detail` object that `parse_detail` falls back
    # to. A page is OK exactly when the parser can read it, so anything the
    # parser accepts has been archived first. A 200 with neither means the
    # markup changed, which must stop the run rather than quietly yield
    # nothing.
    if b"application/ld+json" in doc.body or _DETAIL_KEY.search(flight_text(doc)):
        return Verdict.OK
    return Verdict.EMPTY


# --- payload extraction ------------------------------------------------------


def ld_blocks(raw: RawDoc) -> list[dict]:
    """Every schema.org block in a real `<script>` tag.

    `application/ld+json` also occurs inside the RSC flight as a string, which
    this deliberately does not match.
    """
    out: list[dict] = []
    for chunk in _LD_JSON.findall(raw.body.decode("utf-8", "replace")):
        try:
            parsed = json.loads(chunk.strip())
        except json.JSONDecodeError:
            continue
        for item in parsed if isinstance(parsed, list) else [parsed]:
            if isinstance(item, dict):
                out.append(item)
    return out


def _of_type(blocks: list[dict], wanted: str) -> dict | None:
    for block in blocks:
        kind = block.get("@type")
        if kind == wanted or (isinstance(kind, list) and wanted in kind):
            return block
    return None


def flight_text(raw: RawDoc) -> str:
    """The RSC flight, decoded and concatenated in document order.

    Decoding each literal properly (rather than blanket-replacing `\\"`) keeps
    escaped quotes inside titles and synopses intact, and concatenating first
    means an object split across two chunks still parses.
    """
    parts: list[str] = []
    for literal in _FLIGHT.findall(raw.body.decode("utf-8", "replace")):
        try:
            parts.append(json.loads(f'"{literal}"'))
        except json.JSONDecodeError:
            continue
    return "".join(parts)


def flight_detail(raw: RawDoc, provider: str, external_id: str | None) -> tuple[dict | None, str | None]:
    """The flight's `detail` object for this title, and the `lang` beside it.

    Matched on `provider` and, when known, the id -- never on the first
    `detail` key, since a page could carry another title's card.
    """
    text = flight_text(raw)
    decoder = json.JSONDecoder()
    for match in _DETAIL_KEY.finditer(text):
        start = match.end() - 1
        try:
            obj, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or obj.get("provider") != provider:
            continue
        if external_id and str(obj.get("id")) != external_id:
            continue
        lang = _LANG_AFTER.match(text, end)
        return obj, (lang.group(1) if lang else None)
    return None, None


def decode_poster(url: str | None) -> str | None:
    """The original image behind a ReelFren poster proxy, else `url` unchanged.

    `/p/<channel>/<hash>.<base64url>` -- the suffix is the unpadded base64url of
    the original URL. Only an https result with a host is accepted; anything
    else (a different proxy shape, garbage, http) keeps the published URL.
    """
    if not url:
        return None
    url = url.strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return url or None
    match = _PROXY_PATH.match(parts.path)
    if not match:
        return url or None
    payload = match.group(1)
    try:
        decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return url
    if any(ch.isspace() or ord(ch) < 0x20 for ch in decoded):
        return url
    try:
        original = urlsplit(decoded)
    except ValueError:
        return url
    if original.scheme != "https" or not original.hostname:
        return url
    return decoded


def normalize_lang(value: object) -> str | None:
    """`en-US` -> `en`; the primary subtag only, as NetShort does."""
    if not isinstance(value, str) or not value.strip():
        return None
    primary = re.split(r"[-_]", value.strip().lower(), maxsplit=1)[0]
    return primary if re.fullmatch(r"[a-z]{2,3}", primary) else None


def _int(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _id_sort_key(ref: Ref) -> tuple[int, str]:
    external_id = ref.external_id
    return (int(external_id) if external_id.isdigit() else -1, external_id)


def _id_newer(a: str, b: str) -> bool:
    if a.isdigit() and b.isdigit():
        return int(a) > int(b)
    return a > b


def sitemap_locs(raw: RawDoc) -> list[str]:
    return _LOC.findall(raw.body.decode("utf-8", "replace"))


# --- one provider ------------------------------------------------------------


@dataclass(frozen=True)
class ReelFrenProvider:
    """Everything provider-specific about one ReelFren namespace."""

    #: The path segment and flight `provider` value, e.g. "reelygo".
    key: str
    #: The one language catalogue this adapter ingests.
    lang: str = "en"
    #: Every ReelFren namespace sits behind the same Cloudflare zone.
    uses_flaresolverr: ClassVar[bool] = USES_FLARESOLVERR

    # -- urls --

    @property
    def watch_url_template(self) -> str:
        """Id-only and language-free: the canonical form the site itself names.
        No `?lang=`, because the page does not always honour it (see 10950) and
        a consumer must not read it as a claim about the edition."""
        return f"{BASE_URL}/drama/{self.key}/{{external_id}}"

    def detail_url(self, external_id: str) -> str:
        return f"{BASE_URL}/drama/{self.key}/{external_id}?lang={self.lang}"

    def sitemap_prefix(self) -> str:
        return f"{BASE_URL}/sitemaps/{self.key}-{self.lang}-"

    @property
    def crawl_paths(self) -> tuple[str, ...]:
        """Representative paths for robots_check."""
        return (
            "/",
            SITEMAP_INDEX,
            f"/sitemaps/{self.key}-{self.lang}-1.xml",
            f"/drama/{self.key}/1?lang={self.lang}",
        )

    def external_id_from_url(self, url: str) -> str | None:
        """`https://reelfren.net/drama/<key>/18687-his-lingering-love?lang=en`
        -> `18687`. Slug-less paths work too; other providers' paths do not."""
        try:
            parts = urlsplit(url.strip())
        except ValueError:
            return None
        if parts.hostname and parts.hostname.lower() not in HOSTS:
            return None
        match = re.fullmatch(rf"/drama/{re.escape(self.key)}/(\d+)(?:-[^/]*)?/?", parts.path)
        return match.group(1) if match else None

    def is_detail_url(self, url: str) -> bool:
        return self.external_id_from_url(url) is not None

    @staticmethod
    def is_listing_url(url: str) -> bool:
        """Always False. The only listings used are sitemaps, which carry ids
        and nothing else; reparsing them would seed title-less records for no
        gain. Kept because reparse expects the predicate."""
        return False

    def _is_child_sitemap(self, url: str) -> bool:
        return url.startswith(self.sitemap_prefix()) and url.endswith(".xml")

    # -- parsers --

    def parse_listing(self, raw: RawDoc) -> list[SourceRecord]:
        """Ids out of one provider sitemap, in document order, deduplicated.

        `<loc>` only, and only this provider's `/drama/` paths.
        """
        records: list[SourceRecord] = []
        seen: set[str] = set()
        for loc in sitemap_locs(raw):
            external_id = self.external_id_from_url(loc)
            if external_id and external_id not in seen:
                seen.add(external_id)
                records.append(
                    SourceRecord(
                        external_id=external_id,
                        title="",
                        url=self.detail_url(external_id),
                    )
                )
        return records

    def parse_detail(self, raw: RawDoc) -> SourceRecord:
        blocks = ld_blocks(raw)
        series = _of_type(blocks, "TVSeries")
        external_id = self.external_id_from_url(raw.url) or (
            self.external_id_from_url(str((series or {}).get("url") or ""))
        )
        series_url = str(series.get("url") or "") if series else ""
        if series and series_url:
            published = self.external_id_from_url(series_url)
            if published is None or (external_id and published != external_id):
                # The block names another provider or another title: never
                # attach its name, synopsis, poster or count to this id.
                raise NoStructuredData(
                    f"TVSeries block at {raw.url} identifies {series_url}, "
                    f"not {self.key} {external_id}"
                )
        detail, flight_lang = flight_detail(raw, self.key, external_id)
        if detail and external_id and str(detail.get("id")) != external_id:
            detail = None
        if series is None and detail is None:
            raise NoStructuredData(f"no TVSeries block or flight detail at {raw.url}")
        series = series or {}
        detail = detail or {}
        if not external_id and detail.get("id") is not None:
            external_id = str(detail["id"])
        if not external_id:
            raise NoStructuredData(f"no {self.key} id at {raw.url}")

        title = (series.get("name") or detail.get("title") or "").strip()
        synopsis = (series.get("description") or "").strip() or (
            (detail.get("intro") or "").strip() or None
        )
        image = series.get("image")
        if isinstance(image, list):
            image = image[0] if image else None
        if isinstance(image, dict):
            image = image.get("url")
        poster = decode_poster(image if isinstance(image, str) else None) or decode_poster(
            detail.get("cover") if isinstance(detail.get("cover"), str) else None
        )

        requested = parse_qs(urlsplit(raw.url).query).get("lang", [None])[0]
        record = SourceRecord(
            external_id=external_id,
            title=title,
            url=self.detail_url(external_id),
            lang=normalize_lang(flight_lang) or normalize_lang(requested),
            synopsis=synopsis,
            episode_count=_int(series.get("numberOfEpisodes")) or _int(detail.get("episodes")),
            poster_url=poster,
        )
        record.episodes = self._episodes(external_id, detail.get("videos"))
        return record

    @staticmethod
    def _episodes(external_id: str, videos) -> list[EpisodeRecord]:
        """One row per published episode number, keyed `<title id>-ep-<n>`.

        The same id scheme as NetShort: an episode id is only meaningful inside
        its title, and `vid` here is just the number again. Nothing else on the
        row is kept -- see the module docstring.
        """
        out: list[EpisodeRecord] = []
        seen: set[int] = set()
        for video in videos if isinstance(videos, list) else []:
            if not isinstance(video, dict):
                continue
            number = _int(video.get("episode"))
            if number is None or number < 1 or number in seen:
                continue
            seen.add(number)
            out.append(EpisodeRecord(external_id=f"{external_id}-ep-{number}", number=number))
        return out

    # -- crawl --

    def _sitemap_children(self, ctx: Ctx) -> list[str]:
        """This provider's sitemaps for `lang`, from the index.

        The index is the only place that says how many shards this provider
        has, so there is no fallback: guessing `-1.xml` could read the first
        shard of several and call a partial catalogue complete. An unreadable
        index, or one listing no shard for this provider, fails the run.
        """
        index = ctx.fetcher.get(f"{BASE_URL}{SITEMAP_INDEX}", classify=classify)
        if not index.ok:
            verdicts = dict(getattr(ctx.fetcher, "verdicts", {}) or {})
            raise SitemapUnavailable(
                f"sitemap index answered {getattr(index, 'verdict', 'not ok')} "
                f"(verdicts: {verdicts}); reelfren.net challenges non-browser clients"
            )
        children = list(
            dict.fromkeys(u for u in sitemap_locs(index.doc) if self._is_child_sitemap(u))
        )
        if not children:
            raise SitemapUnavailable(
                f"sitemap index lists no {self.key}-{self.lang} sitemap"
            )
        return children

    def discover(self, ctx: Ctx, mode: Mode) -> Iterator[Ref]:
        """Every id in this provider's `lang` sitemaps.

        The sitemaps are read in full before anything is handed over (two
        files today), so a FULL run knows its size and an INCREMENTAL run can
        order its queue. INCREMENTAL follows NetShort's rules: skip what
        `known_ids` says is fresh; the watermark (highest id seen) is only a
        fallback when `known_ids` is None; never-seen titles go first, newest
        id first, then stale ones longest-unseen first; `max_items` counts
        refs handed over, not ids skipped.
        """
        incremental = mode is Mode.INCREMENTAL
        supplied: set[str] | None = getattr(ctx, "known_ids", None) if incremental else None
        known: set[str] = supplied or set()
        floor = ctx.watermark if incremental and supplied is None else None
        stale_order: dict[str, int] = getattr(ctx, "stale_order", None) or {}

        refs: list[Ref] = []
        seen: set[str] = set()
        newest: str | None = None
        for child in self._sitemap_children(ctx):
            if ctx.cancelled():
                return
            result = ctx.fetcher.get(child, classify=classify)
            if not result.ok:
                # One unreadable child makes the scan partial. Publishing a
                # partial catalogue (and advancing the watermark over it)
                # would look like a finished scan, so fail instead.
                verdicts = dict(getattr(ctx.fetcher, "verdicts", {}) or {})
                raise SitemapUnavailable(
                    f"{child} answered {getattr(result, 'verdict', 'not ok')} "
                    f"(verdicts: {verdicts}); reelfren.net challenges non-browser clients"
                )
            for record in self.parse_listing(result.doc):
                if record.external_id in seen:
                    continue
                seen.add(record.external_id)
                if newest is None or _id_newer(record.external_id, newest):
                    newest = record.external_id
                refs.append(Ref(external_id=record.external_id, url=record.url))
            ctx.progress(len(seen), None, "sitemaps")

        if not refs:
            # Every child loaded but none listed a title of this provider:
            # the sitemap changed shape. Blind, not an empty catalogue.
            raise SitemapUnavailable(
                f"{self.key}-{self.lang} sitemaps listed no {self.key} titles"
            )

        state = getattr(ctx, "state", None)
        if isinstance(state, dict):
            state["catalogue_estimate"] = len(refs)

        if incremental:
            pending: list[Ref] = []
            skipped = 0
            for ref in refs:
                if ref.external_id in known or (floor and not _id_newer(ref.external_id, floor)):
                    skipped += 1
                else:
                    pending.append(ref)
            if isinstance(state, dict):
                state["skipped_known"] = state.get("skipped_known", 0) + skipped
            pending.sort(key=_id_sort_key, reverse=True)
            pending.sort(key=lambda ref: stale_order.get(ref.external_id, -1))
            refs = pending

        yielded = 0
        for ref in refs:
            if ctx.cancelled():
                return
            if ctx.max_items and yielded >= ctx.max_items:
                break
            yielded += 1
            yield ref

        if newest:
            ctx.set_watermark(newest)

    def fetch_detail(self, ctx: Ctx, ref: Ref) -> RawDoc:
        url = ref.url or self.detail_url(ref.external_id)
        result = ctx.fetcher.get(url, classify=classify)
        if not result.ok:
            # Only OK responses are archived, so a non-OK body is never parsed.
            raise DetailUnavailable(
                f"{url} answered {getattr(result, 'verdict', 'not ok')}"
            )
        landed = self.external_id_from_url(result.doc.url)
        if landed != ref.external_id:
            # A redirect to another title or provider. Slug-only redirects keep
            # the id and are fine.
            raise NoStructuredData(
                f"{url} landed on {result.doc.url}, not {self.key} {ref.external_id}"
            )
        return result.doc
