"""ReelyGo adapter -- the first provider indexed off the ReelFren aggregator.

ReelyGo's catalogue is read from reelfren.net, not from a ReelyGo site of its
own. All the parsing and discovery lives in `app/sources/reelfren.py`, whose
docstring carries the measured site notes; this module only binds the
`reelygo` namespace and the English catalogue to the module-level names the
Source contract and `registry.py` expect.

What matters before running it, all measured 2026-12-22:

  * **It needs FlareSolverr.** reelfren.net answers every non-browser client
    (curl, httpx) with a 403 Cloudflare "Just a moment..." interstitial, so
    this source sets `USES_FLARESOLVERR` and will not run without
    `DRAMADEX_FLARESOLVERR_URL`. If clearance fails, `classify` reports
    CHALLENGE, the breaker trips, and `discover` raises `SitemapUnavailable`,
    so a run fails visibly as challenged rather than succeeding with nothing.
  * **English only, by request.** `reelygo-en-*.xml` lists 2,644 titles;
    `reelygo-es-*.xml` (422) is not crawled. No published key links a title's
    English and Spanish pages, so `locale_key` is never set.
  * **The English sitemap is not all English.** Id 10950 serves a Japanese
    title ("四十路の恋、修理屋の夫で実はドン(吹き替え)") with `?lang=en`. `lang` is the
    page's own label, never a guess from the script.
  * **`external_id` is the bare numeric id.** The slug is not load-bearing
    (16 sitemap entries have none) and the id-only URL is canonical, so the
    watch URL is the id-only form and no retitle can create a second row.
  * **No cast, genres, rating or dates** are published; those stay empty.
    Episode rows come from the flight's `videos[]`, numbers only.
  * Robots: `Disallow: /api/`. Sitemaps and detail pages only.
"""

from __future__ import annotations

from app.fetch.types import RateSpec
from app.precedence import PLATFORM
from app.sources import reelfren
from app.sources.base import Ctx
from app.sources.reelfren import DetailUnavailable, NoStructuredData, ReelFrenProvider, SitemapUnavailable

PROVIDER = ReelFrenProvider(key="reelygo", lang="en")

KEY = PROVIDER.key
STUDIO_NAME = "ReelyGo"
#: Authoritative for its own catalogue; see app/precedence.py.
KIND = PLATFORM
BASE_URL = reelfren.BASE_URL
#: `https://reelfren.net/drama/reelygo/{external_id}` -- id-only, no `?lang=`.
WATCH_URL_TEMPLATE = PROVIDER.watch_url_template

#: One request at a time behind Cloudflare, one a second: conservative on a
#: host that already treats automated clients as suspect.
RATE = RateSpec(concurrency=1, min_interval=1.0)

#: Cloudflare-protected: the runner clears reelfren.net through FlareSolverr.
USES_FLARESOLVERR = PROVIDER.uses_flaresolverr
FLARESOLVERR_HOSTS = reelfren.FLARESOLVERR_HOSTS

FORBIDDEN_PATHS = reelfren.FORBIDDEN_PATHS
#: Representative paths this adapter requests, for robots_check.
CRAWL_PATHS = PROVIDER.crawl_paths

classify = reelfren.classify
decode_poster = reelfren.decode_poster
external_id_from_url = PROVIDER.external_id_from_url
is_detail_url = PROVIDER.is_detail_url
is_listing_url = PROVIDER.is_listing_url
parse_listing = PROVIDER.parse_listing
parse_detail = PROVIDER.parse_detail
discover = PROVIDER.discover
fetch_detail = PROVIDER.fetch_detail
detail_url = PROVIDER.detail_url

__all__ = [
    "BASE_URL", "CRAWL_PATHS", "FLARESOLVERR_HOSTS", "FORBIDDEN_PATHS", "KEY", "KIND", "NoStructuredData",
    "PROVIDER", "RATE", "STUDIO_NAME", "SitemapUnavailable", "USES_FLARESOLVERR", "WATCH_URL_TEMPLATE",
    "classify", "decode_poster", "detail_url", "discover", "external_id_from_url",
    "fetch_detail", "is_detail_url", "is_listing_url", "parse_detail", "parse_listing",
    "preflight", "roster",
]


def preflight(ctx: Ctx) -> None:
    """Nothing to establish: no buildId, token or session. Cloudflare
    clearance is the fetch layer's job (`USES_FLARESOLVERR`), solved lazily on
    the first request, not warmed up here."""
    return None


def roster(ctx: Ctx) -> None:
    """ReelFren publishes no cast for ReelyGo titles, so there is no roster."""
    return None
