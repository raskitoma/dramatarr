"""BlinkDrama adapter -- indexed off the FreeDrama aggregator.

BlinkDrama's catalogue is read from freedrama.ai, not from a BlinkDrama site of
its own. All the parsing and discovery lives in `app/sources/freedrama.py`,
whose docstring carries the measured site notes; this module only binds the
`blinkdrama` namespace and the English catalogue to the module-level names the
Source contract and `registry.py` expect.

What matters before running it, all measured 2027-01-01:

  * **Plain HTTP, no FlareSolverr.** freedrama.ai answers a plain client with
    200 and real markup. A challenge, should one appear, classifies as
    CHALLENGE and fails the run loudly (`ListingUnavailable`).
  * **Discovery walks `/en/categories/app/blinkdrama?page=N`**
    (~9,260 titles, 186 pages, 50 a page). The order is popularity, so every run
    walks every page; INCREMENTAL only saves detail fetches.
  * **`external_id` is the full series UUID.** The watch URL is
    `/en/show/show-<first 8 of the UUID>/1`, which the site 301s to the
    current canonical slug; `TitleSource.url` keeps the canonical URL itself.
  * **English only.** `lang` is the `/en/` of the URL, not `series.languages`.
  * **A page naming another provider is rejected** (`ProviderMismatch`) and
    quarantined, never filed under BlinkDrama.
  * Robots: `Disallow: /api/, /media/, /u/, /c/`. Listing and watch pages only.
"""

from __future__ import annotations

from app.fetch.types import RateSpec
from app.precedence import PLATFORM
from app.sources import freedrama
from app.sources.base import Ctx
from app.sources.freedrama import (
    DetailUnavailable,
    FreeDramaProvider,
    ListingUnavailable,
    NoStructuredData,
    ProviderMismatch,
)

PROVIDER = FreeDramaProvider(key="blinkdrama", lang="en")

KEY = PROVIDER.key
STUDIO_NAME = "BlinkDrama"
#: Authoritative for its own catalogue; see app/precedence.py.
KIND = PLATFORM
BASE_URL = freedrama.BASE_URL
#: `https://freedrama.ai/en/show/show-{external_id:.8}/1` -- see
#: `FreeDramaProvider.watch_url_template`.
WATCH_URL_TEMPLATE = PROVIDER.watch_url_template

#: One request at a time, one every 1.5s: polite on a host that does not
#: challenge us and that we would like to keep it that way.
RATE = RateSpec(concurrency=1, min_interval=1.5)

USES_FLARESOLVERR = PROVIDER.uses_flaresolverr

FORBIDDEN_PATHS = freedrama.FORBIDDEN_PATHS
#: Representative paths this adapter requests, for robots_check.
CRAWL_PATHS = PROVIDER.crawl_paths

classify = freedrama.classify
id8_from_url = freedrama.id8_from_url
is_detail_url = PROVIDER.is_detail_url
is_listing_url = PROVIDER.is_listing_url
owns_detail = PROVIDER.owns_detail
listing_url = PROVIDER.listing_url
parse_listing = PROVIDER.parse_listing
parse_detail = PROVIDER.parse_detail
discover = PROVIDER.discover
fetch_detail = PROVIDER.fetch_detail
detail_url = PROVIDER.detail_url

__all__ = [
    "BASE_URL", "CRAWL_PATHS", "DetailUnavailable", "FORBIDDEN_PATHS", "KEY", "KIND",
    "ListingUnavailable", "NoStructuredData", "PROVIDER", "ProviderMismatch", "RATE",
    "STUDIO_NAME", "USES_FLARESOLVERR", "WATCH_URL_TEMPLATE", "classify", "detail_url",
    "discover", "fetch_detail", "id8_from_url", "is_detail_url", "is_listing_url",
    "listing_url", "owns_detail", "parse_detail", "parse_listing", "preflight", "roster",
]


def preflight(ctx: Ctx) -> None:
    """Nothing to establish: no buildId, token, session or clearance."""
    return None


def roster(ctx: Ctx) -> None:
    """FreeDrama publishes no people index, so there is no roster."""
    return None
