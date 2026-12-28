"""robots.txt handling.

Two jobs: decide whether a URL may be fetched, and detect when a site's rules
change. The second matters -- if a source tightens its robots.txt we want to
stop on our own, rather than find out by being blocked.
"""

from __future__ import annotations

import hashlib
import threading
from urllib.parse import urlsplit, urlunsplit

import httpx
from protego import Protego

from app.fetch.flaresolverr import (
    ClearanceRejected,
    FlareSolverrClient,
    FlareSolverrError,
    is_cloudflare_challenge,
)


class RobotsCache:
    def __init__(
        self,
        user_agent: str,
        timeout: float = 15.0,
        *,
        clearance: FlareSolverrClient | None = None,
    ) -> None:
        #: The token rules are matched against. Under FlareSolverr the HTTP
        #: User-Agent is the browser's, but robots.txt is still read for this
        #: one: changing which rules apply is not something a cookie decides.
        self.user_agent = user_agent
        self.timeout = timeout
        #: Shared with the Fetcher, which owns (and closes) it.
        self.clearance = clearance
        self._lock = threading.Lock()
        self._parsers: dict[str, Protego | None] = {}
        self._digests: dict[str, str] = {}
        #: Origins whose robots.txt could not be read through FlareSolverr.
        #: Remembered so every later call fails the same way without another
        #: solve -- and never cached as "no rules", which would allow all.
        self._failures: dict[str, FlareSolverrError] = {}

    @staticmethod
    def _origin(url: str) -> str:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc, "", "", ""))

    def _load(self, origin: str) -> tuple[Protego | None, str]:
        robots_url = f"{origin}/robots.txt"
        protected = self.clearance is not None and self.clearance.applies_to(robots_url)
        try:
            resp = self._get(robots_url)
        except httpx.HTTPError as exc:
            if protected:
                raise FlareSolverrError(
                    f"could not read {robots_url}: {exc}"
                ) from exc
            # Unreachable robots.txt is not permission to crawl freely, but it
            # is also not a reason to halt; treat as no rules and let the rate
            # limiter and breaker do their work.
            return None, ""
        if resp.status_code != 200:
            if protected and resp.status_code not in (404, 410):
                raise FlareSolverrError(
                    f"could not read {robots_url}: HTTP {resp.status_code}"
                )
            return None, ""
        text = resp.text
        return Protego.parse(text), hashlib.sha256(text.encode()).hexdigest()

    def _get(self, url: str) -> httpx.Response:
        solver = self.clearance
        if solver is None or not solver.applies_to(url):
            return httpx.get(
                url,
                timeout=self.timeout,
                follow_redirects=True,
                headers={"User-Agent": self.user_agent},
            )
        return fetch_with_clearance(url, solver, timeout=self.timeout)

    def _parser(self, origin: str) -> Protego | None:
        """The parsed rules for `origin`, or None for "no rules".

        Raises FlareSolverrError for a protected origin whose robots.txt could
        not be read (no clearance, or a challenge that survived a refresh):
        fail closed, since a challenge page is not an absent robots.txt.
        """
        with self._lock:
            if origin in self._parsers:
                return self._parsers[origin]
            failure = self._failures.get(origin)
        if failure is not None:
            raise failure
        try:
            parser, digest = self._load(origin)
        except FlareSolverrError as exc:
            with self._lock:
                self._failures[origin] = exc
            raise
        with self._lock:
            self._parsers[origin] = parser
            if digest:
                self._digests[origin] = digest
        return parser

    def can_fetch(self, url: str) -> bool:
        parser = self._parser(self._origin(url))
        if parser is None:
            return True
        return bool(parser.can_fetch(url, self.user_agent))

    def crawl_delay(self, url: str) -> float | None:
        parser = self._parser(self._origin(url))
        if parser is None:
            return None
        delay = parser.crawl_delay(self.user_agent)
        return float(delay) if delay is not None else None

    def digest(self, url: str) -> str | None:
        """sha256 of the live robots.txt, for change detection."""
        origin = self._origin(url)
        self._parser(origin)
        with self._lock:
            return self._digests.get(origin)


class RobotsDisallowed(RuntimeError):
    def __init__(self, url: str) -> None:
        super().__init__(f"robots.txt disallows {url}")
        self.url = url


def fetch_with_clearance(
    url: str, solver: FlareSolverrClient, *, timeout: float = 15.0
) -> httpx.Response:
    """GET `url` presenting the host's clearance; refresh and retry once on a
    challenge. Used for robots.txt, by this cache and by the robots_check job.

    Raises ClearanceRejected if the retry is challenged too: the interstitial
    is a 403, and a caller reading it as "no robots.txt" would crawl freely.
    """
    cleared = solver.clearance(url)
    resp = httpx.get(
        url,
        timeout=timeout,
        follow_redirects=True,
        headers={"User-Agent": cleared.user_agent},
        cookies=dict(cleared.cookies),
    )
    if is_cloudflare_challenge(resp.status_code, resp.headers, resp.content):
        cleared = solver.clearance(url, stale=cleared)
        resp = httpx.get(
            url,
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": cleared.user_agent},
            cookies=dict(cleared.cookies),
        )
        if is_cloudflare_challenge(resp.status_code, resp.headers, resp.content):
            raise ClearanceRejected(
                f"{cleared.host} still served a Cloudflare challenge for {url} "
                f"after a fresh FlareSolverr clearance (HTTP {resp.status_code})"
            )
    return resp
