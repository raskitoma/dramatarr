"""Browser-backed fetching through the downloader service.

Some hosts (reelfren.net) put every plain HTTP client behind a Cloudflare
managed challenge. For those hosts, and only those, a request is sent to the
downloader's internal ``POST /api/fetch``, which fetches the URL from inside a
real Chrome session that has cleared the challenge and returns the raw
response bytes. Everything around the request -- breaker, robots, rate limit,
classify, retry, archive -- stays in `Fetcher`, unchanged.

Failure mapping mirrors httpx: a transport problem (connection refused, a
401/429/5xx from the endpoint, a malformed reply) raises `BrowserFetchError`,
a subclass of `httpx.TransportError`, so callers that already catch
`httpx.HTTPError` record it as status 0 / `Verdict.ERROR`. An *upstream* 403 or
404 is not a transport problem: it comes back as a `RawDoc` with that status,
and the source's `classify` decides what it means.

Request headers are not forwarded (the endpoint takes only a URL), so
conditional revalidation does not apply to browser hosts: they always answer
with a full body, never 304.
"""

from __future__ import annotations

import base64
import binascii
from urllib.parse import urlsplit

import httpx

from app.fetch.types import RawDoc


class BrowserFetchError(httpx.TransportError):
    """The browser endpoint could not produce an upstream response."""


def parse_hosts(raw: str) -> frozenset[str]:
    return frozenset(h.strip().lower() for h in raw.split(",") if h.strip())


class BrowserTransport:
    def __init__(
        self,
        endpoint: str,
        key: str,
        hosts: frozenset[str] | set[str],
        *,
        timeout: float = 150.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.endpoint = endpoint.rstrip("/") + "/api/fetch"
        self.key = key
        self.hosts = frozenset(h.lower() for h in hosts)
        self.timeout = timeout
        # Injectable for tests (httpx.MockTransport).
        self._transport = transport

    def handles(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        return parts.scheme == "https" and (parts.hostname or "").lower() in self.hosts

    def get(self, url: str) -> RawDoc:
        try:
            with httpx.Client(timeout=self.timeout, transport=self._transport) as client:
                resp = client.post(
                    self.endpoint, json={"url": url}, headers={"x-worker-key": self.key}
                )
        except httpx.HTTPError as exc:
            raise BrowserFetchError(f"browser fetch endpoint unreachable: {exc}") from exc

        if resp.status_code != 200:
            detail = resp.text[:200]
            raise BrowserFetchError(
                f"browser fetch endpoint answered {resp.status_code}: {detail}"
            )
        try:
            payload = resp.json()
            status = int(payload["status"])
            final_url = str(payload.get("finalUrl") or url)
            headers = {
                str(k).lower(): str(v) for k, v in (payload.get("headers") or {}).items()
            }
            body = base64.b64decode(payload.get("bodyBase64") or "", validate=True)
        except (ValueError, KeyError, TypeError, AttributeError, binascii.Error) as exc:
            raise BrowserFetchError(f"malformed browser fetch reply: {exc}") from exc

        return RawDoc(url=final_url, status=status, headers=headers, body=body)


def transport_from_settings(settings=None) -> BrowserTransport | None:
    """The configured transport, or None when browser fetching is disabled."""
    if settings is None:
        from app.config import settings as default

        settings = default
    if not settings.browser_fetch_url:
        return None
    hosts = parse_hosts(settings.browser_fetch_hosts)
    if not hosts:
        return None
    return BrowserTransport(
        settings.browser_fetch_url,
        settings.browser_fetch_key,
        hosts,
        timeout=settings.browser_fetch_timeout,
    )
