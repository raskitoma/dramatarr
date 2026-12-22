"""robots.txt handling.

Two jobs: decide whether a URL may be fetched, and detect when a site's rules
change. The second matters -- if a source tightens its robots.txt we want to
stop on our own, rather than find out by being blocked.
"""

from __future__ import annotations

import hashlib
import threading
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

import httpx
from protego import Protego

if TYPE_CHECKING:
    from app.fetch.browser import BrowserTransport

_FROM_SETTINGS: object = object()


class RobotsCache:
    def __init__(
        self,
        user_agent: str,
        timeout: float = 15.0,
        *,
        browser: BrowserTransport | None | object = _FROM_SETTINGS,
    ) -> None:
        """`browser`: hosts it handles have robots.txt fetched through it.
        Cloudflare answers plain httpx with a 403 there, which would otherwise
        read as "no rules" and silently allow everything."""
        self.user_agent = user_agent
        self.timeout = timeout
        if browser is _FROM_SETTINGS:
            from app.fetch.browser import transport_from_settings

            browser = transport_from_settings()
        self.browser: BrowserTransport | None = browser  # type: ignore[assignment]
        self._lock = threading.Lock()
        self._parsers: dict[str, Protego | None] = {}
        self._digests: dict[str, str] = {}

    @staticmethod
    def _origin(url: str) -> str:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc, "", "", ""))

    def _load(self, origin: str) -> tuple[Protego | None, str]:
        robots_url = f"{origin}/robots.txt"
        if self.browser is not None and self.browser.handles(robots_url):
            try:
                doc = self.browser.get(robots_url)
            except httpx.HTTPError as exc:
                raise RobotsUnavailable(robots_url) from exc
            if doc.status == 200:
                ctype = (doc.header("content-type") or "").lower()
                head = doc.body[:2048].lstrip().lower()
                if (
                    "html" in ctype
                    or head.startswith((b"<!doctype", b"<html"))
                    or b"_cf_chl_opt" in doc.body
                ):
                    # A challenge page served with 200 parses as "no rules".
                    raise RobotsUnavailable(robots_url)
                text = doc.text()
                return Protego.parse(text), hashlib.sha256(text.encode()).hexdigest()
            if doc.status in (404, 410):
                # The site publishes no robots.txt: no rules, as for httpx.
                return None, ""
            # 403 challenge, 5xx, endpoint trouble: temporary. Not cached, and
            # not read as permission.
            raise RobotsUnavailable(robots_url)
        try:
            resp = httpx.get(
                robots_url,
                timeout=self.timeout,
                follow_redirects=True,
                headers={"User-Agent": self.user_agent},
            )
        except httpx.HTTPError:
            # Unreachable robots.txt is not permission to crawl freely, but it
            # is also not a reason to halt; treat as no rules and let the rate
            # limiter and breaker do their work.
            return None, ""
        if resp.status_code != 200:
            return None, ""
        text = resp.text
        return Protego.parse(text), hashlib.sha256(text.encode()).hexdigest()

    def _parser(self, origin: str) -> Protego | None:
        with self._lock:
            if origin in self._parsers:
                return self._parsers[origin]
        parser, digest = self._load(origin)  # RobotsUnavailable propagates, uncached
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


class RobotsUnavailable(RuntimeError):
    """robots.txt for a browser-fetched host could not be read right now.

    Unlike an unreachable robots.txt over plain httpx (treated as no rules),
    this is not cached and the request is refused, so the next attempt asks
    again instead of crawling a site whose rules were never seen."""

    def __init__(self, url: str) -> None:
        super().__init__(f"robots.txt temporarily unavailable for {url}")


class RobotsDisallowed(RuntimeError):
    def __init__(self, url: str) -> None:
        super().__init__(f"robots.txt disallows {url}")
        self.url = url
