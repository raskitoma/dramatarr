"""Cloudflare clearance from a FlareSolverr instance, for sources that opt in.

Some sources sit behind a Cloudflare challenge that no plain HTTP client
passes (ReelFren, measured 2026-12-22: every curl/httpx request is a 403 "Just
a moment..." interstitial). FlareSolverr runs a real browser, solves the
challenge once, and hands back the `cf_clearance` cookie plus the exact
User-Agent it was issued to. Replaying both over plain httpx then answers 200
for robots.txt, raw sitemap XML and SSR detail pages alike, so the rest of the
pipeline -- robots, rate limit, classify, archive -- stays exactly as it is.

What this module deliberately does and does not do:

  * **It always solves against `<origin>/robots.txt`, with
    `returnOnlyCookies`.** Asking FlareSolverr for an `.xml` URL fails inside
    FlareSolverr ("no such element: html"): Chrome renders XML without an
    `<html>` element. The clearance is per-host, not per-URL, so solving the
    cheapest page on the host and reusing the cookie is both correct and
    sufficient. The actual request is always made by httpx.
  * **One solve per host at a time.** A solve takes ~12s of browser time. A
    per-host lock plus a generation counter means N requests that find an
    empty cache -- or N that all hit a challenge with the same stale cookie --
    cause exactly one solve; the rest wait and reuse its result.
  * **Opt-in per source** (`USES_FLARESOLVERR` on the adapter module, see
    `app/sources/base.py`). Nothing here runs for a source that has not asked
    for it, and such sources work with `DRAMADEX_FLARESOLVERR_URL` unset.
  * **Cookie values are never logged** and never appear in an exception or a
    repr. `cf_clearance` is a bearer credential for the host. Names only.

Synchronous on purpose: the whole fetch layer (`Fetcher`, `RobotsCache`,
`DomainLimiter`) is a blocking httpx.Client guarded by threading locks, and the
adapters call it from plain functions. An asyncio client would need an event
loop per call and its locks would not exclude other threads.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import urlsplit, urlunsplit

import httpx

log = logging.getLogger(__name__)

ENV_URL = "DRAMADEX_FLARESOLVERR_URL"

#: Seconds added to FlareSolverr's own `maxTimeout` for the HTTP call to it:
#: FlareSolverr answers with an error at maxTimeout, and we want that error
#: message rather than a bare client-side timeout.
_HTTP_MARGIN = 15.0

#: Only the head of a body is inspected; an interstitial is small and its
#: markers come early, while a real detail page can be megabytes.
_SNIFF_BYTES = 256 * 1024

#: Strings that appear on Cloudflare's challenge interstitial. `challenge-
#: platform` on its own is NOT included: Cloudflare injects a
#: `/cdn-cgi/challenge-platform/scripts/jsd/` beacon into healthy pages too,
#: and those pages are 200s. Here it is only consulted on a 403/503.
_CHALLENGE_MARKERS = (
    b"just a moment",
    b"performing security verification",
    b"cf-turnstile",
    b"_cf_chl_opt",
    b"challenges.cloudflare.com",
    b"/cdn-cgi/challenge-platform",
    b"cf-browser-verification",
    b"checking your browser",
)


class FlareSolverrError(RuntimeError):
    """FlareSolverr could not produce a clearance. Never carries cookie values."""


class FlareSolverrConfigError(FlareSolverrError, ValueError):
    """DRAMADEX_FLARESOLVERR_URL is unusable (empty where needed, or malformed).

    A FlareSolverrError, so callers that skip a protected source on a failed
    solve skip it on bad configuration too; also a ValueError, because that is
    what a bad value is.
    """


class FlareSolverrNotConfigured(FlareSolverrConfigError):
    """A source needs FlareSolverr and DRAMADEX_FLARESOLVERR_URL is empty."""


class ClearanceRejected(FlareSolverrError):
    """The host still served a Cloudflare challenge after a fresh clearance."""


def is_cloudflare_challenge(
    status_code: int, headers: Mapping[str, str] | None, body: bytes | None
) -> bool:
    """Whether a response is Cloudflare's challenge, not the content.

    Only 403 and 503 qualify: those are the statuses Cloudflare serves its
    interstitial with. A 200 interstitial is left to the source's `classify`
    (ReelFren's handles it), because retrying a 200 here would mean guessing.
    """
    if status_code not in (403, 503):
        return False
    lowered = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    if lowered.get("cf-mitigated", "").strip().lower() == "challenge":
        return True
    head = (body or b"")[:_SNIFF_BYTES].lower()
    return any(marker in head for marker in _CHALLENGE_MARKERS)


def normalize_endpoint(url: str) -> str:
    """Validate a FlareSolverr URL and make it end in `/v1`.

    `http://host:8191`, `http://host:8191/` and `http://host:8191/v1` all mean
    the same endpoint; operators write all three.
    """
    raw = (url or "").strip()
    try:
        parts = urlsplit(raw)
        hostname = parts.hostname
    except ValueError as exc:
        raise FlareSolverrConfigError(
            f"{ENV_URL} must be an http(s) URL such as http://host:8191/v1, got {raw!r}"
        ) from exc
    if parts.scheme not in ("http", "https") or not parts.netloc or not hostname:
        raise FlareSolverrConfigError(
            f"{ENV_URL} must be an http(s) URL such as http://host:8191/v1, got {raw!r}"
        )
    path = parts.path.rstrip("/")
    if not path.endswith("/v1"):
        path = f"{path}/v1"
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def _cookie_matches(domain: str | None, host: str) -> bool:
    """RFC 6265 domain-match. An empty domain is a host-only cookie for `host`."""
    if not domain:
        return True
    d = domain.strip().lstrip(".").lower()
    return bool(d) and (host == d or host.endswith("." + d))


@dataclass(frozen=True)
class Clearance:
    """A solved clearance for one host: cookies plus the UA they were issued to.

    `cf_clearance` is bound to the User-Agent (and the egress IP), so the two
    are only ever used together.
    """

    host: str
    cookies: Mapping[str, str] = field(repr=False)
    user_agent: str
    generation: int
    obtained_at: datetime

    def __repr__(self) -> str:  # never let a cookie value reach a log line
        return (
            f"Clearance(host={self.host!r}, cookies={sorted(self.cookies)}, "
            f"generation={self.generation}, obtained_at={self.obtained_at:%Y-%m-%dT%H:%M:%SZ})"
        )

    def headers(self) -> dict[str, str]:
        """Request headers that present this clearance."""
        out = {"User-Agent": self.user_agent}
        if self.cookies:
            out["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        return out


class FlareSolverrClient:
    """Per-host cached Cloudflare clearance, solved through FlareSolverr."""

    def __init__(
        self,
        url: str,
        *,
        timeout_ms: int = 60000,
        hosts: Iterable[str] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.endpoint = normalize_endpoint(url)
        self.timeout_ms = max(1000, int(timeout_ms))
        #: Hosts this client clears. None means any host it is asked about;
        #: a source passes its own hosts so a stray off-site URL (a poster
        #: CDN, say) is fetched plainly instead of costing a browser solve.
        self.hosts = frozenset(h.lower() for h in hosts) if hosts else None
        #: Successful solves, for logging and stats.
        self.solve_count = 0
        self._client = httpx.Client(
            timeout=self.timeout_ms / 1000 + _HTTP_MARGIN, transport=transport
        )
        self._guard = threading.Lock()
        self._host_locks: dict[str, threading.Lock] = {}
        self._cache: dict[str, Clearance] = {}
        self._generation = 0

    # -- lifecycle -----------------------------------------------------------

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> FlareSolverrClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- public --------------------------------------------------------------

    def applies_to(self, url: str) -> bool:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        return self.hosts is None or parts.hostname.lower() in self.hosts

    def clearance(self, url: str, *, stale: Clearance | None = None) -> Clearance:
        """The clearance for `url`'s host, solving only if there is none.

        Pass `stale` -- the clearance a request was just challenged with -- to
        ask for a fresh one. If another thread already replaced it while this
        one waited, that replacement is returned and no second solve runs.
        """
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        key = parts.netloc.lower()

        def usable(current: Clearance | None) -> bool:
            return current is not None and (
                stale is None or current.generation != stale.generation
            )

        with self._guard:
            current = self._cache.get(key)
            if usable(current):
                return current  # type: ignore[return-value]
            lock = self._host_locks.setdefault(key, threading.Lock())

        with lock:
            # Re-check under the host lock: whoever held it may have solved.
            with self._guard:
                current = self._cache.get(key)
            if usable(current):
                return current  # type: ignore[return-value]
            origin = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
            cookies, user_agent = self._solve(origin, host)
            with self._guard:
                self._generation += 1
                self.solve_count += 1
                fresh = Clearance(
                    host=host,
                    cookies=cookies,
                    user_agent=user_agent,
                    generation=self._generation,
                    obtained_at=datetime.now(UTC),
                )
                self._cache[key] = fresh
            return fresh

    def refresh(self, url: str, stale: Clearance) -> Clearance:
        return self.clearance(url, stale=stale)

    # -- internals -----------------------------------------------------------

    def _solve(self, origin: str, host: str) -> tuple[dict[str, str], str]:
        target = f"{origin}/robots.txt"
        payload = {
            "cmd": "request.get",
            "url": target,
            "maxTimeout": self.timeout_ms,
            "returnOnlyCookies": True,
        }
        started = time.monotonic()
        try:
            resp = self._client.post(self.endpoint, json=payload)
        except httpx.HTTPError as exc:
            raise FlareSolverrError(
                f"FlareSolverr at {self.endpoint} unreachable while clearing {host}: "
                f"{type(exc).__name__}"
            ) from None
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise FlareSolverrError(
                f"FlareSolverr answered HTTP {resp.status_code} with no JSON while clearing {host}"
            )
        if data.get("status") != "ok":
            message = str(data.get("message") or "")[:200]
            raise FlareSolverrError(
                f"FlareSolverr failed to clear {host} (HTTP {resp.status_code}): {message}"
            )
        solution = data.get("solution")
        if not isinstance(solution, dict):
            raise FlareSolverrError(f"FlareSolverr returned no solution for {host}")
        user_agent = str(solution.get("userAgent") or "").strip()
        if not user_agent:
            raise FlareSolverrError(f"FlareSolverr returned no userAgent for {host}")

        now = time.time()
        cookies: dict[str, str] = {}
        for raw in solution.get("cookies") or ():
            if not isinstance(raw, dict):
                continue
            name, value = raw.get("name"), raw.get("value")
            if not name or not value or not isinstance(name, str) or not isinstance(value, str):
                continue
            if not _cookie_matches(raw.get("domain"), host):
                continue
            expires = raw.get("expires")
            if isinstance(expires, (int, float)) and 0 < expires < now:
                continue
            cookies[name] = value

        log.info(
            "flaresolverr: cleared %s in %.1fs (solve #%d; cookies: %s)",
            host,
            time.monotonic() - started,
            self.solve_count + 1,
            ", ".join(sorted(cookies)) or "none",
        )
        if "cf_clearance" not in cookies:
            log.warning("flaresolverr: no cf_clearance cookie for %s", host)
        return cookies, user_agent


def for_source(module: object) -> FlareSolverrClient | None:
    """The clearance client a source needs, or None if it does not use one.

    Raises `FlareSolverrNotConfigured` -- before any request is made -- for a
    source that opted in when `DRAMADEX_FLARESOLVERR_URL` is empty. Running
    such a source without it would only produce a wall of challenges.
    """
    from app.config import settings
    from app.sources.base import uses_flaresolverr

    if not uses_flaresolverr(module):
        return None
    url = (settings.flaresolverr_url or "").strip()
    key = getattr(module, "KEY", getattr(module, "__name__", "source"))
    if not url:
        raise FlareSolverrNotConfigured(
            f"source {key!r} is behind Cloudflare and needs FlareSolverr: "
            f"set {ENV_URL} (e.g. http://flaresolverr:8191/v1)"
        )
    return FlareSolverrClient(
        url,
        timeout_ms=settings.flaresolverr_timeout_ms,
        hosts=getattr(module, "FLARESOLVERR_HOSTS", None),
    )
