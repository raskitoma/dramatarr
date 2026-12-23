"""FlareSolverr clearance for Cloudflare-protected sources (ReelFren / ReelyGo).

No network anywhere: FlareSolverr and reelfren.net are both fakes driven over
httpx.MockTransport. The fake site behaves like Cloudflare does in front of
reelfren.net -- a 403 "Just a moment..." interstitial unless the request
carries the currently valid `cf_clearance` AND the exact User-Agent it was
issued to.

What these pin, in order of how quietly each would fail:

  * a source that never opted in is byte-for-byte unaffected;
  * a challenge that a refresh clears never reaches the breaker;
  * a persistent challenge costs exactly one refresh, never a loop;
  * N concurrent requests cost one solve, not N browser sessions;
  * no cookie value ever appears in a log line, repr or exception.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

import httpx
import pytest

from app.config import settings
from app.fetch import robots as robots_mod
from app.fetch.archive import Archive
from app.fetch.breaker import CircuitBreaker
from app.fetch.client import Fetcher
from app.fetch.flaresolverr import (
    Clearance,
    ClearanceRejected,
    FlareSolverrClient,
    FlareSolverrConfigError,
    FlareSolverrError,
    FlareSolverrNotConfigured,
    for_source,
    is_cloudflare_challenge,
    normalize_endpoint,
)
from app.fetch.ratelimit import RateLimiterRegistry
from app.fetch.robots import RobotsCache
from app.fetch.types import RateSpec, Verdict
from app.sources import dramabox, reelfren, reelygo
from app.sources.base import uses_flaresolverr

FIXTURES = Path(__file__).parent / "fixtures"
CHROME_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/142.0 Safari/537.36"
SECRET_PREFIX = "S3CR3T-clearance-"
FS_URL = "http://10.0.50.240:8191/v1"

CF_INTERSTITIAL = (
    b"<!DOCTYPE html><html lang=\"en-US\"><head><title>Just a moment...</title>"
    b"</head><body><script>window._cf_chl_opt={cvId:'3'};</script>"
    b"<script src=\"/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1\"></script>"
    b"</body></html>"
)
ROBOTS = b"User-agent: *\nAllow: /\nDisallow: /api/\n"
SITEMAP = (FIXTURES / "reelygo_sitemap_en.body").read_bytes()
DETAIL = (FIXTURES / "reelygo_detail_18687.body").read_bytes()


# --- fakes -------------------------------------------------------------------


class FakeFlareSolverr:
    """Issues `S3CR3T-clearance-<n>` on the n-th solve. Optionally slow."""

    def __init__(self, delay: float = 0.0, extra_cookies: list[dict] | None = None) -> None:
        self.delay = delay
        self.extra_cookies = extra_cookies or []
        self.calls: list[dict] = []
        self.issued = 0
        self.fail_with: str | None = None
        self._lock = threading.Lock()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        with self._lock:
            self.calls.append(payload)
        if self.delay:
            time.sleep(self.delay)
        if self.fail_with:
            return httpx.Response(500, json={"status": "error", "message": self.fail_with})
        with self._lock:
            self.issued += 1
            token = f"{SECRET_PREFIX}{self.issued}"
        return httpx.Response(
            200,
            json={
                "status": "ok",
                "message": "Challenge solved!",
                "solution": {
                    "url": payload["url"],
                    "status": 200,
                    "userAgent": CHROME_UA,
                    "cookies": [
                        {"name": "cf_clearance", "value": token, "domain": ".reelfren.net",
                         "path": "/", "expires": time.time() + 3600},
                        *self.extra_cookies,
                    ],
                },
            },
        )


class FakeSite:
    """reelfren.net behind Cloudflare: 403 interstitial unless cleared."""

    def __init__(self, accept: str | None = f"{SECRET_PREFIX}1", always_challenge: bool = False):
        self.accept = accept
        self.always_challenge = always_challenge
        self.requests: list[httpx.Request] = []
        self._lock = threading.Lock()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self._lock:
            self.requests.append(request)
        cookie = request.headers.get("cookie", "")
        cleared = (
            not self.always_challenge
            and self.accept is not None
            and f"cf_clearance={self.accept}" in cookie
            and request.headers.get("user-agent") == CHROME_UA
        )
        if not cleared:
            return httpx.Response(
                403,
                headers={"cf-mitigated": "challenge", "server": "cloudflare"},
                content=CF_INTERSTITIAL,
                request=request,
            )
        path = request.url.path
        if path == "/robots.txt":
            return httpx.Response(200, content=ROBOTS, request=request)
        if path.endswith(".xml"):
            return httpx.Response(
                200, headers={"content-type": "application/xml"}, content=SITEMAP,
                request=request,
            )
        if path.startswith("/drama/reelygo/"):
            # Distinct per URL: Archive.put names its temp file by body hash,
            # so identical bodies written concurrently would race on it.
            return httpx.Response(
                200, headers={"content-type": "text/html"},
                content=DETAIL + f"<!-- {request.url.path} -->".encode(), request=request,
            )
        return httpx.Response(404, request=request)


class PlainSite:
    """A site with no Cloudflare in front of it."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, content=b"User-agent: *\nAllow: /\n", request=request)
        return httpx.Response(200, content=b'{"ok": true}', request=request)


def route_module_get(monkeypatch, handler) -> None:
    """Point the module-level `httpx.get` (RobotsCache, robots_check) at a fake."""

    def fake_get(url, *, timeout=None, follow_redirects=None, headers=None, cookies=None, **_):
        request = httpx.Request("GET", url, headers=headers or {}, cookies=cookies)
        return handler(request)

    monkeypatch.setattr(robots_mod.httpx, "get", fake_get)


def solver(fs: FakeFlareSolverr, **kw) -> FlareSolverrClient:
    return FlareSolverrClient(FS_URL, transport=httpx.MockTransport(fs), **kw)


def fetcher_for(tmp_path, site, clearance, *, breaker=None, concurrency=1, **kw) -> Fetcher:
    limiters = RateLimiterRegistry(RateSpec(concurrency=concurrency, min_interval=0.0))
    f = Fetcher(
        settings.user_agent,
        Archive(tmp_path / "archive"),
        limiters,
        RobotsCache(settings.user_agent, clearance=clearance),
        breaker,
        clearance=clearance,
        **kw,
    )
    f._client.close()
    f._client = httpx.Client(
        transport=httpx.MockTransport(site),
        follow_redirects=True,
        headers={"User-Agent": settings.user_agent},
    )
    return f


@pytest.fixture(autouse=True)
def _no_backoff_sleep(monkeypatch):
    # Pushback backoff sleeps up to a minute; the tests only care that it ran.
    monkeypatch.setattr(Fetcher, "_sleep_backoff", staticmethod(lambda *a, **k: None))


# --- endpoint ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("http://10.0.50.240:8191", "http://10.0.50.240:8191/v1"),
        ("http://10.0.50.240:8191/", "http://10.0.50.240:8191/v1"),
        ("http://10.0.50.240:8191/v1", "http://10.0.50.240:8191/v1"),
        ("http://10.0.50.240:8191/v1/", "http://10.0.50.240:8191/v1"),
        ("  https://fs.lan/proxy  ", "https://fs.lan/proxy/v1"),
    ],
)
def test_endpoint_is_normalised_to_v1(given, expected) -> None:
    assert normalize_endpoint(given) == expected


@pytest.mark.parametrize("bad", ["", "   ", "10.0.50.240:8191", "ftp://host/v1", "http://", "file:///x"])
def test_endpoint_must_be_http_or_https(bad) -> None:
    with pytest.raises(FlareSolverrConfigError, match="DRAMADEX_FLARESOLVERR_URL") as info:
        normalize_endpoint(bad)
    # Both: callers skipping a source on FlareSolverrError catch it, and it is
    # still the ValueError a bad value has always been.
    assert isinstance(info.value, FlareSolverrError)
    assert isinstance(info.value, ValueError)


def test_a_malformed_url_is_a_config_error_from_the_factory(monkeypatch) -> None:
    monkeypatch.setattr(settings, "flaresolverr_url", "flaresolverr:8191")
    with pytest.raises(FlareSolverrConfigError, match="DRAMADEX_FLARESOLVERR_URL"):
        for_source(reelygo)


# --- challenge detection -----------------------------------------------------


def test_challenge_detection() -> None:
    assert is_cloudflare_challenge(403, {"cf-mitigated": "challenge"}, b"")
    assert is_cloudflare_challenge(403, {"CF-Mitigated": "Challenge"}, b"")
    assert is_cloudflare_challenge(403, {}, CF_INTERSTITIAL)
    assert is_cloudflare_challenge(503, {}, b"<title>Just a moment...</title>")
    assert is_cloudflare_challenge(403, {}, b"Performing security verification")
    assert is_cloudflare_challenge(403, {}, b'<div class="cf-turnstile"></div>')
    # Not a challenge: a plain 403, a 404, and a healthy 200 carrying the beacon.
    assert not is_cloudflare_challenge(403, {"server": "cloudflare"}, b"Forbidden")
    assert not is_cloudflare_challenge(404, {"cf-mitigated": "challenge"}, CF_INTERSTITIAL)
    assert not is_cloudflare_challenge(
        200, {}, b"<html><script src='/cdn-cgi/challenge-platform/scripts/jsd/main.js'>"
    )


# --- solving and caching -----------------------------------------------------


def test_solves_against_robots_txt_with_only_cookies() -> None:
    fs = FakeFlareSolverr()
    with solver(fs, timeout_ms=45000) as client:
        client.clearance("https://reelfren.net/sitemaps/reelygo-en-1.xml")
    assert fs.calls == [{
        "cmd": "request.get",
        "url": "https://reelfren.net/robots.txt",
        "maxTimeout": 45000,
        "returnOnlyCookies": True,
    }]


def test_one_solve_serves_every_request_to_the_host(tmp_path, monkeypatch) -> None:
    fs, site = FakeFlareSolverr(), FakeSite()
    route_module_get(monkeypatch, site)
    client = solver(fs)
    with fetcher_for(tmp_path, site, client) as f:
        for url in (
            "https://reelfren.net/sitemaps/reelygo-en-1.xml",
            "https://reelfren.net/drama/reelygo/18687?lang=en",
            "https://reelfren.net/drama/reelygo/10950?lang=en",
        ):
            assert f.get(url, classify=reelygo.classify).ok
    assert len(fs.calls) == 1
    assert client.solve_count == 1
    # Every request -- robots.txt included -- carried the cookie and the
    # browser's exact User-Agent, not DramadexBot's.
    for req in site.requests:
        assert req.headers["user-agent"] == CHROME_UA
        assert f"cf_clearance={SECRET_PREFIX}1" in req.headers["cookie"]


def test_cookies_are_filtered_to_the_target_host() -> None:
    fs = FakeFlareSolverr(extra_cookies=[
        {"name": "__cf_bm", "value": "bm", "domain": "reelfren.net"},
        {"name": "host_only", "value": "h", "domain": ""},
        {"name": "other", "value": "x", "domain": ".example.com"},
        {"name": "lookalike", "value": "x", "domain": "notreelfren.net"},
        {"name": "empty", "value": "", "domain": ".reelfren.net"},
        {"name": "", "value": "nameless", "domain": ".reelfren.net"},
        {"name": "expired", "value": "old", "domain": ".reelfren.net", "expires": 1000},
        {"name": "session", "value": "s", "domain": ".reelfren.net", "expires": -1},
    ])
    with solver(fs) as client:
        cleared = client.clearance("https://www.reelfren.net/x")
    assert set(cleared.cookies) == {"cf_clearance", "__cf_bm", "host_only", "session"}
    assert cleared.user_agent == CHROME_UA


def test_no_cookie_value_reaches_logs_reprs_or_errors(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    fs = FakeFlareSolverr()
    with solver(fs) as client:
        cleared = client.clearance("https://reelfren.net/robots.txt")
        assert SECRET_PREFIX not in repr(cleared)
        assert SECRET_PREFIX not in str(cleared)
        assert "cf_clearance" in caplog.text  # the name is logged, the value is not
        assert SECRET_PREFIX not in caplog.text

    # A solution that carries cookies but is otherwise unusable must not put
    # those cookies into the exception message.
    def no_ua(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ok", "solution": {
            "cookies": [{"name": "cf_clearance", "value": SECRET_PREFIX + "x",
                         "domain": ".reelfren.net"}]}})

    with FlareSolverrClient(FS_URL, transport=httpx.MockTransport(no_ua)) as client:
        with pytest.raises(FlareSolverrError) as exc:
            client.clearance("https://reelfren.net/")
    assert "userAgent" in str(exc.value)
    assert SECRET_PREFIX not in str(exc.value)
    assert SECRET_PREFIX not in caplog.text


def test_a_failed_solve_raises_with_flaresolverrs_message() -> None:
    fs = FakeFlareSolverr()
    fs.fail_with = "Error solving the challenge. Timeout after 60.0 seconds."
    with solver(fs) as client, pytest.raises(FlareSolverrError, match="Timeout after 60"):
        client.clearance("https://reelfren.net/")


def test_unreachable_flaresolverr_is_a_clearance_error_not_an_http_error() -> None:
    def down(request):
        raise httpx.ConnectError("refused")

    with FlareSolverrClient(FS_URL, transport=httpx.MockTransport(down)) as client:
        with pytest.raises(FlareSolverrError, match="unreachable"):
            client.clearance("https://reelfren.net/")


# --- concurrency -------------------------------------------------------------


def test_concurrent_requests_on_an_empty_cache_cost_one_solve() -> None:
    fs = FakeFlareSolverr(delay=0.2)
    client = solver(fs)
    barrier = threading.Barrier(8)
    results: list[Clearance] = []

    def worker():
        barrier.wait()
        results.append(client.clearance("https://reelfren.net/drama/reelygo/1"))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    client.close()
    assert len(fs.calls) == 1
    assert len({c.generation for c in results}) == 1


def test_concurrent_challenges_on_a_stale_cookie_cost_one_refresh(tmp_path, monkeypatch) -> None:
    fs, site = FakeFlareSolverr(delay=0.2), FakeSite()
    route_module_get(monkeypatch, site)
    client = solver(fs)
    f = fetcher_for(tmp_path, site, client, concurrency=8, obey_robots=False)
    assert f.robots.can_fetch("https://reelfren.net/")  # prime: solve #1, accepted
    site.accept = f"{SECRET_PREFIX}2"           # Cloudflare rotates: #1 is now stale

    barrier = threading.Barrier(8)
    verdicts: list[Verdict] = []

    def worker(n: int):
        barrier.wait()
        verdicts.append(f.get(f"https://reelfren.net/drama/reelygo/{n}", classify=reelygo.classify).verdict)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    f.close()
    assert verdicts == [Verdict.OK] * 8
    assert client.solve_count == 2  # the prime, plus ONE refresh for all eight


# --- refresh, retry and the breaker ------------------------------------------


@pytest.mark.parametrize("status", [403, 503])
def test_a_challenge_is_refreshed_and_retried_without_touching_the_breaker(
    tmp_path, monkeypatch, status
) -> None:
    fs = FakeFlareSolverr()
    site = FakeSite()
    original = site.__call__

    def handler(request):
        resp = original(request)
        if resp.status_code == 403 and status == 503:
            return httpx.Response(503, content=CF_INTERSTITIAL, request=request)
        return resp

    route_module_get(monkeypatch, handler)
    client = solver(fs)
    breaker = CircuitBreaker("reelygo", threshold=1)
    f = fetcher_for(tmp_path, handler, client, breaker=breaker, obey_robots=False)
    # Prime both the clearance and robots.txt while solve #1 is accepted, so
    # the refresh under test is the Fetcher's own, not RobotsCache's.
    assert f.robots.can_fetch("https://reelfren.net/")
    site.accept = f"{SECRET_PREFIX}2"

    result = f.get("https://reelfren.net/sitemaps/reelygo-en-1.xml", classify=reelygo.classify)
    f.close()
    assert result.ok
    assert b"<urlset" in result.doc.body
    assert client.solve_count == 2
    # Threshold 1: a single recorded challenge would have opened it.
    assert not breaker.is_open
    assert dict(f.verdicts) == {"ok": 1}


def test_a_persistent_challenge_gets_one_refresh_and_never_loops(tmp_path, monkeypatch) -> None:
    fs, site = FakeFlareSolverr(), FakeSite(always_challenge=True)
    route_module_get(monkeypatch, site)
    client = solver(fs)
    f = fetcher_for(tmp_path, site, client, obey_robots=False, max_attempts=4)
    result = f.get("https://reelfren.net/sitemaps/reelygo-en-1.xml", classify=reelygo.classify)
    f.close()
    assert result.verdict is Verdict.CHALLENGE
    paths = [r.url.path for r in site.requests]
    # robots.txt (read for crawl-delay even with obey_robots off) is its own
    # request: one try, one refresh, one retry, and it stops.
    assert paths.count("/robots.txt") == 2
    # The sitemap: 1 + 1 retry on the first attempt, then ONE per remaining
    # attempt -- no further refreshes, however many attempts are left.
    assert paths.count("/sitemaps/reelygo-en-1.xml") == 5
    # Initial solve + robots' one refresh + the fetch's one refresh.
    assert client.solve_count == 3
    assert f.verdicts["challenge"] == 4


def test_robots_cache_refreshes_once_on_a_challenge(monkeypatch) -> None:
    fs, site = FakeFlareSolverr(), FakeSite(accept=f"{SECRET_PREFIX}2")
    route_module_get(monkeypatch, site)
    client = solver(fs)
    robots = RobotsCache(settings.user_agent, clearance=client)
    assert robots.can_fetch("https://reelfren.net/drama/reelygo/1")
    assert not robots.can_fetch("https://reelfren.net/api/home")
    assert client.solve_count == 2
    client.close()


def test_a_persistent_challenge_on_robots_txt_is_not_cached_as_allow_all(monkeypatch) -> None:
    fs, site = FakeFlareSolverr(), FakeSite(always_challenge=True)
    route_module_get(monkeypatch, site)
    client = solver(fs)
    robots = RobotsCache(settings.user_agent, clearance=client)
    with pytest.raises(ClearanceRejected, match="reelfren.net"):
        robots.can_fetch("https://reelfren.net/drama/reelygo/1")
    # Nothing that reads as "no rules" was cached for the origin...
    assert "https://reelfren.net" not in robots._parsers
    assert "https://reelfren.net" not in robots._digests
    # ...and every later question fails the same way, without another solve
    # or another request: fail closed, cheaply.
    with pytest.raises(ClearanceRejected):
        robots.can_fetch("https://reelfren.net/api/home")
    with pytest.raises(ClearanceRejected):
        robots.crawl_delay("https://reelfren.net/drama/reelygo/1")
    assert client.solve_count == 2
    assert [r.url.path for r in site.requests] == ["/robots.txt", "/robots.txt"]
    client.close()


def test_the_fetcher_refuses_a_protected_url_whose_robots_is_unreadable(tmp_path, monkeypatch) -> None:
    fs, site = FakeFlareSolverr(), FakeSite(always_challenge=True)
    route_module_get(monkeypatch, site)
    f = fetcher_for(tmp_path, site, solver(fs))
    with pytest.raises(ClearanceRejected):
        f.get("https://reelfren.net/drama/reelygo/1", classify=reelygo.classify)
    f.close()
    # Only robots.txt was ever requested; the page itself never was.
    assert {r.url.path for r in site.requests} == {"/robots.txt"}


# --- the end-to-end flow -----------------------------------------------------


def test_robots_sitemap_and_detail_flow_through_robots_cache_and_fetcher(tmp_path, monkeypatch) -> None:
    fs, site = FakeFlareSolverr(), FakeSite()
    route_module_get(monkeypatch, site)
    client = solver(fs, hosts=reelygo.FLARESOLVERR_HOSTS)
    with fetcher_for(tmp_path, site, client) as f:
        sitemap = f.get("https://reelfren.net/sitemaps/reelygo-en-1.xml", classify=reelygo.classify)
        detail = f.get(reelygo.detail_url("18687"), classify=reelygo.classify)
        assert f.robots.digest("https://reelfren.net/") is not None
        # The robots rules still apply, matched for OUR token.
        with pytest.raises(robots_mod.RobotsDisallowed):
            f.get("https://reelfren.net/api/home")

    assert sitemap.ok and detail.ok
    refs = reelygo.parse_listing(sitemap.doc)
    assert refs and all(r.external_id for r in refs)
    record = reelygo.parse_detail(detail.doc)
    assert record.external_id == "18687"
    assert [r.url.path for r in site.requests][:3] == [
        "/robots.txt", "/sitemaps/reelygo-en-1.xml", "/drama/reelygo/18687",
    ]
    assert len(fs.calls) == 1
    assert fs.calls[0]["url"] == "https://reelfren.net/robots.txt"


def test_fetcher_close_closes_the_clearance_client(tmp_path) -> None:
    client = solver(FakeFlareSolverr())
    with fetcher_for(tmp_path, PlainSite(), client):
        pass
    assert client._client.is_closed


# --- opt-in and configuration ------------------------------------------------


def test_only_reelfren_sources_opt_in() -> None:
    assert uses_flaresolverr(reelygo)
    assert uses_flaresolverr(reelfren)
    assert reelfren.ReelFrenProvider(key="other").uses_flaresolverr
    assert not uses_flaresolverr(dramabox)
    from app.sources import registry

    opted = [k for k in registry.ADAPTERS if uses_flaresolverr(registry.load(k))]
    assert opted == ["reelygo"]


def test_missing_url_raises_naming_the_variable(monkeypatch) -> None:
    monkeypatch.setattr(settings, "flaresolverr_url", "")
    with pytest.raises(FlareSolverrNotConfigured, match="DRAMADEX_FLARESOLVERR_URL"):
        for_source(reelygo)
    monkeypatch.setattr(settings, "flaresolverr_url", "   ")
    with pytest.raises(FlareSolverrNotConfigured, match="reelygo"):
        for_source(reelygo)


def test_configured_url_builds_a_host_scoped_client(monkeypatch) -> None:
    monkeypatch.setattr(settings, "flaresolverr_url", "http://10.0.50.240:8191")
    monkeypatch.setattr(settings, "flaresolverr_timeout_ms", 30000)
    client = for_source(reelygo)
    assert client is not None
    try:
        assert client.endpoint == FS_URL
        assert client.timeout_ms == 30000
        assert client.applies_to("https://reelfren.net/sitemap.xml")
        # Poster CDNs are not cleared: no browser solve for an image host.
        assert not client.applies_to("https://hwfreepubcf.titianpte.net/a.jpg")
    finally:
        client.close()


def test_the_runner_refuses_an_opted_in_source_without_the_url(monkeypatch) -> None:
    """The runner builds clearance before the Fetcher, so the run dies -- with
    the variable named -- before a single request is made."""
    from app.jobs import runner

    monkeypatch.setattr(settings, "flaresolverr_url", "")
    sent = []
    monkeypatch.setattr(httpx.Client, "send", lambda self, *a, **k: sent.append(a))
    with pytest.raises(FlareSolverrNotConfigured, match="DRAMADEX_FLARESOLVERR_URL"):
        runner.flaresolverr_for(runner._load("reelygo"))
    assert sent == []


def test_only_crawling_jobs_need_flaresolverr() -> None:
    from app.jobs import runner
    from app.models import JobType

    assert JobType.FULL_CATALOG in runner._CRAWLING_JOBS
    assert JobType.INCREMENTAL in runner._CRAWLING_JOBS
    # Reparse reads the archive only; it must run with the URL unset.
    assert JobType.REPARSE not in runner._CRAWLING_JOBS


def test_non_cloudflare_sources_are_untouched_without_the_url(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "flaresolverr_url", "")
    assert for_source(dramabox) is None

    site = PlainSite()
    route_module_get(monkeypatch, site)
    limiters = RateLimiterRegistry(RateSpec(concurrency=1, min_interval=0.0))
    with Fetcher(settings.user_agent, Archive(tmp_path / "a"), limiters,
                 RobotsCache(settings.user_agent), clearance=for_source(dramabox)) as f:
        f._client = httpx.Client(
            transport=httpx.MockTransport(site),
            headers={"User-Agent": settings.user_agent},
        )
        assert f.clearance is None
        assert f.get("https://www.dramabox.com/x").ok
    for req in site.requests:
        assert req.headers["user-agent"] == settings.user_agent
        assert "cookie" not in req.headers


def test_off_host_urls_skip_flaresolverr_entirely(tmp_path, monkeypatch) -> None:
    fs, site = FakeFlareSolverr(), PlainSite()
    route_module_get(monkeypatch, site)
    client = solver(fs, hosts=reelygo.FLARESOLVERR_HOSTS)
    with fetcher_for(tmp_path, site, client) as f:
        assert f.get("https://hwfreepubcf.titianpte.net/poster.jpg").ok
    assert fs.calls == []
    assert all("cookie" not in r.headers for r in site.requests)


# --- robots_check job ---------------------------------------------------------


@pytest.fixture
def rc_session(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app.models import Base, Source

    engine = create_engine(f"sqlite:///{tmp_path}/r.db", future=True)
    Base.metadata.create_all(engine)
    with Session(engine, future=True) as s:
        s.add(Source(id=1, key="dramabox", base_url="https://www.dramabox.com"))
        s.add(Source(id=2, key="reelygo", base_url="https://reelfren.net"))
        s.commit()
        yield s


def test_robots_check_skips_only_the_opted_in_source_without_the_url(rc_session, monkeypatch) -> None:
    from app.jobs import robots_check

    monkeypatch.setattr(settings, "flaresolverr_url", "")
    site = PlainSite()
    route_module_get(monkeypatch, site)
    stats = robots_check.run_robots_check(rc_session)
    by_key = {r["source"]: r for r in stats["reports"]}
    assert by_key["dramabox"]["status"] == 200
    assert "DRAMADEX_FLARESOLVERR_URL" in by_key["reelygo"]["action"]
    assert [r.url.host for r in site.requests] == ["www.dramabox.com"]


def test_robots_check_reads_a_protected_robots_through_flaresolverr(rc_session, monkeypatch) -> None:
    from app.jobs import robots_check
    from app.models import Source

    fs, site = FakeFlareSolverr(), FakeSite()
    route_module_get(monkeypatch, site)
    monkeypatch.setattr(settings, "flaresolverr_url", FS_URL)
    real = FlareSolverrClient

    monkeypatch.setattr(
        "app.fetch.flaresolverr.FlareSolverrClient",
        lambda url, **kw: real(url, transport=httpx.MockTransport(fs), **kw),
    )
    report = robots_check.check_source(rc_session, rc_session.get(Source, 2))
    assert report["status"] == 200
    assert report["allowed"] is True
    assert len(fs.calls) == 1


def test_robots_check_skips_a_protected_source_on_a_malformed_url(rc_session, monkeypatch) -> None:
    from app.jobs import robots_check
    from app.models import SourceState

    monkeypatch.setattr(settings, "flaresolverr_url", "flaresolverr:8191")
    site = PlainSite()
    route_module_get(monkeypatch, site)
    stats = robots_check.run_robots_check(rc_session)
    by_key = {r["source"]: r for r in stats["reports"]}
    assert stats["checked"] == 2
    assert by_key["dramabox"]["status"] == 200
    assert by_key["reelygo"]["action"].startswith("skipped (")
    assert "DRAMADEX_FLARESOLVERR_URL" in by_key["reelygo"]["action"]
    assert [r.url.host for r in site.requests] == ["www.dramabox.com"]
    # The audit for the healthy source was committed, not lost with the run.
    rc_session.expire_all()
    state = rc_session.query(SourceState).filter_by(source_id=1).one_or_none()
    assert state is not None and state.robots_sha256


def test_robots_check_skips_a_protected_source_still_challenged_after_refresh(
    rc_session, monkeypatch
) -> None:
    from app.jobs import robots_check
    from app.models import SourceState

    fs, site = FakeFlareSolverr(), FakeSite(always_challenge=True)
    route_module_get(monkeypatch, site)
    monkeypatch.setattr(settings, "flaresolverr_url", FS_URL)
    real = FlareSolverrClient
    monkeypatch.setattr(
        "app.fetch.flaresolverr.FlareSolverrClient",
        lambda url, **kw: real(url, transport=httpx.MockTransport(fs), **kw),
    )
    stats = robots_check.run_robots_check(rc_session)
    by_key = {r["source"]: r for r in stats["reports"]}
    assert "Cloudflare challenge" in by_key["reelygo"]["action"]
    assert by_key["reelygo"]["status"] is None
    rc_session.expire_all()
    assert rc_session.query(SourceState).filter_by(source_id=2).one_or_none() is None


def test_normalize_endpoint_malformed_ipv6_raises_config_error():
    with pytest.raises(FlareSolverrConfigError):
        normalize_endpoint("http://[::1")


def test_robots_protected_origin_fails_closed_on_503_and_timeout(monkeypatch):
    def _fs_handler(request):
        return httpx.Response(
            200,
            json={
                "status": "ok",
                "message": "Challenge solved!",
                "solution": {
                    "userAgent": "FakeChrome/152",
                    "cookies": [
                        {"name": "cf_clearance", "value": "tok-503", "domain": ".reelfren.net"}
                    ],
                },
            },
        )

    solver = FlareSolverrClient(
        "http://fs:8191/v1",
        hosts={"reelfren.net"},
        transport=httpx.MockTransport(_fs_handler),
    )
    cache_503 = RobotsCache("DramadexBot/0.1", clearance=solver)
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **kw: httpx.Response(503, text="Service Unavailable"),
    )
    with pytest.raises(FlareSolverrError, match="HTTP 503"):
        cache_503.can_fetch("https://reelfren.net/drama/reelygo/1")

    cache_to = RobotsCache("DramadexBot/0.1", clearance=solver)
    def _raise_timeout(url, **kw):
        raise httpx.ReadTimeout("timed out")
    monkeypatch.setattr(httpx, "get", _raise_timeout)
    with pytest.raises(FlareSolverrError, match="timed out"):
        cache_to.can_fetch("https://reelfren.net/drama/reelygo/1")


def test_fetcher_preserves_clearance_cookie_across_307_redirect(tmp_path):
    def _fs_handler(request):
        return httpx.Response(
            200,
            json={
                "status": "ok",
                "message": "Challenge solved!",
                "solution": {
                    "userAgent": "FakeChrome/152",
                    "cookies": [
                        {"name": "cf_clearance", "value": "tok-redir", "domain": ".reelfren.net"}
                    ],
                },
            },
        )

    seen_cookies = []

    def _origin_handler(request):
        seen_cookies.append((request.url.path, request.headers.get("cookie", "")))
        if request.url.path == "/drama/reelygo/100":
            return httpx.Response(307, headers={"Location": "/drama/reelygo/100-slug"})
        return httpx.Response(200, text="<html>ok</html>")

    solver = FlareSolverrClient(
        "http://fs:8191/v1",
        hosts={"reelfren.net"},
        transport=httpx.MockTransport(_fs_handler),
    )
    fetcher = Fetcher(
        archive=Archive(tmp_path / "archive"),
        user_agent="DramadexBot/0.1",
        clearance=solver,
        obey_robots=False,
    )
    fetcher._client = httpx.Client(
        transport=httpx.MockTransport(_origin_handler),
        follow_redirects=True,
        headers={"User-Agent": "DramadexBot/0.1"},
    )
    try:
        res = fetcher.get("https://reelfren.net/drama/reelygo/100")
        assert res.doc.status == 200
        assert res.verdict == Verdict.OK
        assert seen_cookies == [
            ("/drama/reelygo/100", "cf_clearance=tok-redir"),
            ("/drama/reelygo/100-slug", "cf_clearance=tok-redir"),
        ]
    finally:
        fetcher.close()
