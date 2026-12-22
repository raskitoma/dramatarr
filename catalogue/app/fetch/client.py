"""The fetch pipeline.

Order of operations for every request:

    breaker  ->  robots  ->  rate limit  ->  conditional headers
             ->  HTTP    ->  classify    ->  backoff/retry  ->  archive

The HTTP step is httpx, except for hosts configured for browser-backed
fetching (`app/fetch/browser.py`), which go through the downloader's real
browser. Only that one step differs; everything around it is shared.

`classify` is supplied by the source, not shared, because the failure
signatures genuinely conflict: an empty list body means "no results" on
DramaBox and "you were blocked" on ReelShort.
"""

from __future__ import annotations

import random
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from app.fetch.archive import Archive
from app.fetch.breaker import CircuitBreaker
from app.fetch.browser import BrowserTransport, transport_from_settings
from app.fetch.ratelimit import RateLimiterRegistry
from app.fetch.robots import RobotsCache, RobotsDisallowed, RobotsUnavailable
from app.fetch.types import PUSHBACK, RawDoc, Verdict

Classifier = Callable[[RawDoc], Verdict]


def default_classify(doc: RawDoc) -> Verdict:
    if doc.status == 404:
        return Verdict.NOT_FOUND
    if doc.status == 429:
        return Verdict.RATE_LIMITED
    if doc.status in (401, 403, 503):
        return Verdict.CHALLENGE
    if doc.status >= 400:
        return Verdict.ERROR
    if not doc.body:
        return Verdict.EMPTY
    return Verdict.OK


@dataclass(frozen=True)
class FetchResult:
    doc: RawDoc
    verdict: Verdict
    from_cache: bool = False

    @property
    def ok(self) -> bool:
        return self.verdict is Verdict.OK


def _retry_after(doc: RawDoc) -> float | None:
    raw = doc.header("retry-after")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


#: "Use the configured browser transport" -- distinct from an explicit None.
_FROM_SETTINGS: object = object()


class Fetcher:
    def __init__(
        self,
        user_agent: str,
        archive: Archive,
        limiters: RateLimiterRegistry | None = None,
        robots: RobotsCache | None = None,
        breaker: CircuitBreaker | None = None,
        *,
        timeout: float = 30.0,
        max_attempts: int = 4,
        obey_robots: bool = True,
        browser: BrowserTransport | None | object = _FROM_SETTINGS,
    ) -> None:
        """`browser`: defaults to the configured transport (disabled unless
        `DRAMADEX_BROWSER_FETCH_URL` is set). Pass None to force plain httpx --
        the image fetchers do."""
        self.user_agent = user_agent
        self.browser: BrowserTransport | None = (
            transport_from_settings() if browser is _FROM_SETTINGS else browser  # type: ignore[assignment]
        )
        self.archive = archive
        self.limiters = limiters or RateLimiterRegistry()
        self.robots = robots or RobotsCache(user_agent, browser=self.browser)
        self.breaker = breaker
        self.max_attempts = max_attempts
        self.obey_robots = obey_robots
        #: Verdict tally for the run. `challenge` being non-zero is the signal
        #: that pacing is wrong for a source.
        self.verdicts: Counter[str] = Counter()
        self._client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"},
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Fetcher:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        classify: Classifier | None = None,
        revalidate: bool = False,
    ) -> FetchResult:
        if self.breaker is not None:
            self.breaker.check()
        if self.obey_robots:
            try:
                allowed = self.robots.can_fetch(url)
            except RobotsUnavailable as exc:
                # Rules unknown for now: refuse this request rather than crawl blind.
                raise RobotsDisallowed(url) from exc
            if not allowed:
                raise RobotsDisallowed(url)

        classifier = classify or default_classify
        limiter = self.limiters.for_url(url)

        crawl_delay = self.robots.crawl_delay(url)
        if crawl_delay:
            limiter.backoff(crawl_delay)

        request_headers = dict(headers or {})
        if revalidate:
            request_headers.update(self.archive.conditional_headers(url))

        last: FetchResult | None = None
        for attempt in range(1, self.max_attempts + 1):
            with limiter:
                try:
                    doc = self._request(url, request_headers)
                except httpx.HTTPError as exc:
                    doc = RawDoc(url=url, status=0, headers={}, body=str(exc).encode())
                    last = FetchResult(doc, Verdict.ERROR)
                    self._record(Verdict.ERROR)
                    self._sleep_backoff(limiter, attempt, None)
                    continue

            # Unchanged since last fetch: serve the archived body.
            if doc.status == 304:
                cached = self.archive.get(url)
                if cached is not None:
                    self._record(Verdict.OK)
                    return FetchResult(cached, Verdict.OK, from_cache=True)

            # The browser endpoint follows redirects itself, and robots were
            # only checked for the URL we asked for. Check where it landed.
            if (
                self.obey_robots
                and self.browser is not None
                and self.browser.handles(url)
                and doc.url
                and doc.url != url
            ):
                try:
                    landed_allowed = self.robots.can_fetch(doc.url)
                except RobotsUnavailable:
                    landed_allowed = False
                if not landed_allowed:
                    raise RobotsDisallowed(doc.url)

            verdict = classifier(doc)
            self._record(verdict)
            last = FetchResult(doc, verdict)

            if verdict in PUSHBACK:
                self._sleep_backoff(limiter, attempt, _retry_after(doc))
                continue

            if verdict is Verdict.OK:
                self.archive.put(doc)
            return last

        assert last is not None
        return last

    def _request(self, url: str, headers: dict[str, str]) -> RawDoc:
        """The one HTTP step. Raises httpx.HTTPError on transport failure."""
        if self.browser is not None and self.browser.handles(url):
            return self.browser.get(url)
        resp = self._client.get(url, headers=headers)
        return RawDoc(
            url=str(resp.url),
            status=resp.status_code,
            headers={k.lower(): v for k, v in resp.headers.items()},
            body=resp.content,
        )

    def _record(self, verdict: Verdict) -> None:
        self.verdicts[str(verdict)] += 1
        if self.breaker is not None:
            self.breaker.record(verdict)

    @staticmethod
    def _sleep_backoff(limiter, attempt: int, retry_after: float | None) -> None:
        # Honour Retry-After when offered; otherwise exponential with jitter.
        # ReelShort's WAF challenge clears in ~34s, so the ceiling is generous.
        delay = retry_after if retry_after is not None else min(60.0, 2.0**attempt)
        delay += random.uniform(0, delay * 0.25)
        limiter.backoff(delay)
        time.sleep(delay)
