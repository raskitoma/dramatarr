"""Browser-backed fetching through the downloader's `POST /api/fetch`.

Only hosts configured for it go through the browser; every other host stays on
plain httpx. The browser endpoint is faked with `httpx.MockTransport`, so no
network and no Chrome are involved.
"""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from app import config
from app.fetch import client as client_mod
from app.fetch.archive import Archive
from app.fetch.breaker import CircuitBreaker
from app.fetch.browser import BrowserTransport, parse_hosts, transport_from_settings
from app.fetch.client import Fetcher
from app.fetch.robots import RobotsCache
from app.fetch.types import Verdict
from app.jobs import robots_check
from app.sources import reelfren

KEY = "worker-key"
HOSTS = frozenset({"reelfren.net", "www.reelfren.net"})
SITEMAP = b'<?xml version="1.0"?><sitemapindex><sitemap><loc>https://reelfren.net/sitemaps/reelygo-en-1.xml</loc></sitemap></sitemapindex>'
ROBOTS = "User-agent: *\nAllow: /\nDisallow: /api/\n"
INTERSTITIAL = b"<!DOCTYPE html><html><head><title>Just a moment...</title></head><body><script>window._cf_chl_opt={}</script></body></html>"


def reply(status: int, body: bytes, final_url: str | None = None, headers: dict | None = None):
    def build(url: str) -> dict:
        return {
            "status": status,
            "finalUrl": final_url or url,
            "headers": headers or {"content-type": "application/xml"},
            "bodyBase64": base64.b64encode(body).decode(),
        }

    return build


class Endpoint:
    """A fake downloader: maps upstream URLs to JSON replies, records calls."""

    def __init__(self, routes: dict | None = None, *, status: int = 200, raise_exc: Exception | None = None):
        self.routes = routes or {}
        self.status = status
        self.raise_exc = raise_exc
        self.calls: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        self.calls.append({"url": payload["url"], "key": request.headers.get("x-worker-key"), "path": request.url.path})
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.status != 200:
            return httpx.Response(self.status, json={"error": "nope"})
        build = self.routes.get(payload["url"]) or reply(404, b"")
        return httpx.Response(200, json=build(payload["url"]))

    def transport(self) -> BrowserTransport:
        return BrowserTransport(
            "http://downloader:3000", KEY, HOSTS, transport=httpx.MockTransport(self)
        )


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(client_mod.time, "sleep", lambda _s: None)


@pytest.fixture
def no_plain_robots(monkeypatch):
    """Plain-host robots.txt answers 404 (no rules) without touching the network."""
    seen: list[str] = []

    def fake_get(url, **_kw):
        seen.append(url)
        return httpx.Response(404, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    return seen


def make_fetcher(tmp_path, browser, **kw) -> Fetcher:
    fetcher = Fetcher(
        "TestBot/1",
        Archive(tmp_path / "archive"),
        robots=RobotsCache("TestBot/1", browser=browser),
        browser=browser,
        max_attempts=kw.pop("max_attempts", 1),
        **kw,
    )
    return fetcher


def plain_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def test_a_browser_host_is_fetched_through_the_endpoint(tmp_path, no_plain_robots) -> None:
    endpoint = Endpoint({
        "https://reelfren.net/robots.txt": reply(200, ROBOTS.encode(), headers={"content-type": "text/plain"}),
        "https://reelfren.net/sitemap.xml": reply(200, SITEMAP, headers={"content-type": "application/xml", "etag": '"v1"'}),
    })
    fetcher = make_fetcher(tmp_path, endpoint.transport())
    fetcher._client = plain_client(lambda r: pytest.fail(f"httpx used for {r.url}"))

    result = fetcher.get("https://reelfren.net/sitemap.xml", classify=reelfren.classify)

    assert result.verdict is Verdict.OK
    assert result.doc.body == SITEMAP
    assert result.doc.header("etag") == '"v1"'
    assert [c["url"] for c in endpoint.calls] == [
        "https://reelfren.net/robots.txt",
        "https://reelfren.net/sitemap.xml",
    ]
    assert all(c["key"] == KEY and c["path"] == "/api/fetch" for c in endpoint.calls)
    # OK bodies are archived exactly as with httpx.
    assert fetcher.archive.get("https://reelfren.net/sitemap.xml").body == SITEMAP
    assert no_plain_robots == []


def test_the_final_url_after_redirects_is_the_doc_url(tmp_path, no_plain_robots) -> None:
    endpoint = Endpoint({
        "https://reelfren.net/drama/reelygo/1-slug": reply(200, b"<html>ld+json</html>", final_url="https://reelfren.net/drama/reelygo/1"),
    })
    fetcher = make_fetcher(tmp_path, endpoint.transport(), obey_robots=False)
    result = fetcher.get("https://reelfren.net/drama/reelygo/1-slug")
    assert result.doc.url == "https://reelfren.net/drama/reelygo/1"


def test_other_hosts_stay_on_plain_httpx(tmp_path, no_plain_robots) -> None:
    endpoint = Endpoint()
    fetcher = make_fetcher(tmp_path, endpoint.transport())
    fetcher._client = plain_client(lambda r: httpx.Response(200, content=b'{"ok":1}'))

    for url in (
        "https://www.dramabox.com/x",
        "https://www.reelshort.com/x",
        "https://www.imdb.com/x",
        "http://reelfren.net/x",  # scheme matters too: only https is routed
        "https://cdn.reelfren.net.example/x",
    ):
        assert fetcher.get(url).verdict is Verdict.OK, url
    assert endpoint.calls == []


@pytest.mark.parametrize(
    "endpoint",
    [
        Endpoint(status=401),
        Endpoint(status=429),
        Endpoint(status=502),
        Endpoint(status=504),
        Endpoint(raise_exc=httpx.ConnectError("connection refused")),
        Endpoint(raise_exc=httpx.ReadTimeout("slow")),
    ],
    ids=["401", "429", "502", "504", "refused", "timeout"],
)
def test_endpoint_failures_are_transport_errors(tmp_path, endpoint) -> None:
    breaker = CircuitBreaker("reelygo")
    fetcher = make_fetcher(tmp_path, endpoint.transport(), breaker=breaker, obey_robots=False, max_attempts=2)
    fetcher.robots._parsers["https://reelfren.net"] = None

    result = fetcher.get("https://reelfren.net/sitemap.xml", classify=reelfren.classify)

    assert result.verdict is Verdict.ERROR
    assert result.doc.status == 0
    assert len(endpoint.calls) == 2, "retried like any transport error"
    assert fetcher.verdicts["error"] == 2
    assert fetcher.archive.get("https://reelfren.net/sitemap.xml") is None


def test_a_malformed_endpoint_reply_is_an_error(tmp_path) -> None:
    transport = BrowserTransport(
        "http://downloader:3000", KEY, HOSTS,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"not json")),
    )
    fetcher = make_fetcher(tmp_path, transport, obey_robots=False)
    fetcher.robots._parsers["https://reelfren.net"] = None
    result = fetcher.get("https://reelfren.net/sitemap.xml")
    assert result.verdict is Verdict.ERROR and result.doc.status == 0


def test_an_upstream_challenge_is_classified_as_challenge(tmp_path) -> None:
    endpoint = Endpoint({"https://reelfren.net/sitemap.xml": reply(403, INTERSTITIAL, headers={"content-type": "text/html"})})
    breaker = CircuitBreaker("reelygo")
    fetcher = make_fetcher(tmp_path, endpoint.transport(), breaker=breaker, obey_robots=False)
    fetcher.robots._parsers["https://reelfren.net"] = None

    result = fetcher.get("https://reelfren.net/sitemap.xml", classify=reelfren.classify)

    assert result.verdict is Verdict.CHALLENGE
    assert result.doc.status == 403
    assert fetcher.verdicts["challenge"] == 1
    assert fetcher.archive.get("https://reelfren.net/sitemap.xml") is None


def test_a_200_interstitial_is_still_a_challenge(tmp_path) -> None:
    endpoint = Endpoint({"https://reelfren.net/sitemap.xml": reply(200, INTERSTITIAL)})
    fetcher = make_fetcher(tmp_path, endpoint.transport(), obey_robots=False)
    fetcher.robots._parsers["https://reelfren.net"] = None
    assert fetcher.get("https://reelfren.net/sitemap.xml", classify=reelfren.classify).verdict is Verdict.CHALLENGE


def test_robots_for_a_browser_host_is_read_through_the_browser(no_plain_robots) -> None:
    endpoint = Endpoint({"https://reelfren.net/robots.txt": reply(200, ROBOTS.encode())})
    robots = RobotsCache("TestBot/1", browser=endpoint.transport())

    assert robots.can_fetch("https://reelfren.net/drama/reelygo/1") is True
    assert robots.can_fetch("https://reelfren.net/api/home") is False
    assert robots.digest("https://reelfren.net/") is not None
    assert [c["url"] for c in endpoint.calls] == ["https://reelfren.net/robots.txt"], "cached per origin"

    # A plain host still uses httpx directly.
    robots.can_fetch("https://www.dramabox.com/x")
    assert no_plain_robots == ["https://www.dramabox.com/robots.txt"]
    assert len(endpoint.calls) == 1


def test_robots_check_reads_browser_hosts_through_the_browser(monkeypatch) -> None:
    endpoint = Endpoint({"https://reelfren.net/robots.txt": reply(200, ROBOTS.encode())})
    transport = endpoint.transport()

    assert robots_check.fetch_robots("https://reelfren.net/robots.txt", "Bot", browser=transport) == (ROBOTS, 200)

    blocked = Endpoint({"https://reelfren.net/robots.txt": reply(403, INTERSTITIAL)}).transport()
    assert robots_check.fetch_robots("https://reelfren.net/robots.txt", "Bot", browser=blocked) == (None, 403)

    down = Endpoint(status=502).transport()
    assert robots_check.fetch_robots("https://reelfren.net/robots.txt", "Bot", browser=down) == (None, 0)

    plain: list[str] = []
    monkeypatch.setattr(httpx, "get", lambda url, **kw: plain.append(url) or httpx.Response(200, text="User-agent: *", request=httpx.Request("GET", url)))
    assert robots_check.fetch_robots("https://www.dramabox.com/robots.txt", "Bot", browser=transport)[1] == 200
    assert plain == ["https://www.dramabox.com/robots.txt"]
    assert len(endpoint.calls) == 1


def test_disabled_unless_a_url_is_configured(monkeypatch) -> None:
    assert transport_from_settings(config.Settings(_env_file=None, browser_fetch_url="")) is None
    assert transport_from_settings(
        config.Settings(_env_file=None, browser_fetch_url="http://d:3000", browser_fetch_hosts=" ")
    ) is None

    enabled = transport_from_settings(
        config.Settings(_env_file=None, browser_fetch_url="http://downloader:3000/", browser_fetch_key="k")
    )
    assert enabled is not None
    assert enabled.endpoint == "http://downloader:3000/api/fetch"
    assert enabled.handles("https://reelfren.net/sitemap.xml")
    assert enabled.handles("https://WWW.reelfren.net/x")
    assert not enabled.handles("https://www.dramabox.com/x")
    assert parse_hosts("a.example, B.example,,") == frozenset({"a.example", "b.example"})


def test_fetcher_and_robots_pick_up_the_configured_transport(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config.settings, "browser_fetch_url", "")
    with Fetcher("Bot", Archive(tmp_path)) as off:
        assert off.browser is None
        assert off.robots.browser is None

    monkeypatch.setattr(config.settings, "browser_fetch_url", "http://downloader:3000")
    monkeypatch.setattr(config.settings, "browser_fetch_hosts", "reelfren.net")
    with Fetcher("Bot", Archive(tmp_path)) as on:
        assert on.browser is not None and on.browser.handles("https://reelfren.net/")
        assert on.robots.browser is not None
    assert RobotsCache("Bot").browser is not None
    # The image fetchers opt out explicitly.
    with Fetcher("Bot", Archive(tmp_path), browser=None) as images:
        assert images.browser is None
