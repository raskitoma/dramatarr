"""ReelyGo (on ReelFren) parsing, classification and discovery, offline.

Fixtures are real responses captured from a browser on 2026-12-22 -- a plain
HTTP client is challenged by Cloudflare on every reelfren.net URL, which is
itself pinned below so a blocked run can never read as an empty catalogue.
"""

from __future__ import annotations

import base64

import pytest

from app.fetch.types import RawDoc, Verdict
from app.sources import reelfren, reelygo
from app.sources.base import Mode
from app.sources.registry import ADAPTERS, PLATFORM_KEYS, load

DETAIL_18687_POSTER = "https://hwfreepubcf.titianpte.net/playlet/1795511621_wChnEDF6sH.jpg"
DETAIL_10950_POSTER = "https://hwfreepubcf.titianpte.net/playlet/1788527430_28Fj3cpEZS.jpg"
JA_TITLE = "四十路の恋、修理屋の夫で実はドン(吹き替え)"

FIXTURE_IDS = [
    "100", "10060", "10061", "10062", "10063", "10067", "101", "10100",
    "10119", "10178", "10181", "10182", "10950", "12513", "12699", "18687",
]


@pytest.fixture
def d18687(fixture):
    return reelygo.parse_detail(fixture("reelygo_detail_18687"))


@pytest.fixture
def d10950(fixture):
    return reelygo.parse_detail(fixture("reelygo_detail_10950_ja"))


# --- registration ------------------------------------------------------------


def test_reelygo_is_registered_as_a_platform_and_reelfren_is_not() -> None:
    assert ADAPTERS["reelygo"] == "app.sources.reelygo"
    assert "reelygo" in PLATFORM_KEYS
    # The shared engine is not a studio and must never get a source row.
    assert "reelfren" not in ADAPTERS
    module = load("reelygo")
    assert module.KEY == "reelygo"
    assert module.STUDIO_NAME == "ReelyGo"
    assert module.BASE_URL == "https://reelfren.net"


def test_watch_url_is_the_durable_id_only_form() -> None:
    assert reelygo.WATCH_URL_TEMPLATE == "https://reelfren.net/drama/reelygo/{external_id}"
    assert reelygo.WATCH_URL_TEMPLATE.format(external_id="10950") == (
        "https://reelfren.net/drama/reelygo/10950"
    )


def test_crawl_paths_stay_out_of_the_robots_disallowed_api() -> None:
    assert reelygo.FORBIDDEN_PATHS == ("/api/",)
    for path in reelygo.CRAWL_PATHS:
        assert not path.startswith("/api/"), path
    assert "/sitemap.xml" in reelygo.CRAWL_PATHS


def test_scheduled_on_a_night_of_its_own() -> None:
    from app.jobs.daemon import SCHEDULE
    from app.models import JobType

    mine = {e.job_type: e.weekday for e in SCHEDULE if e.source_key == "reelygo"}
    assert JobType.INCREMENTAL in mine and mine[JobType.INCREMENTAL] is None
    assert mine[JobType.FULL_CATALOG] == 2
    weekly = [e.weekday for e in SCHEDULE if e.weekday is not None]
    assert len(weekly) == len(set(weekly))


# --- ids ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://reelfren.net/drama/reelygo/18687-his-lingering-love", "18687"),
        ("https://reelfren.net/drama/reelygo/18687-his-lingering-love?lang=en", "18687"),
        ("https://reelfren.net/drama/reelygo/10950", "10950"),
        ("https://reelfren.net/drama/reelygo/10950/", "10950"),
        ("https://reelfren.net/drama/reelygo/10950?lang=en", "10950"),
        ("https://reelfren.net/drama/reelygo/10950-x?lang=en#top", "10950"),
        ("/drama/reelygo/42", "42"),
        # Another provider's namespace, a non-title page, another host.
        ("https://reelfren.net/drama/otherprov/18687-his-lingering-love", None),
        ("https://reelfren.net/watch/reelygo/10950?ep=1", None),
        ("https://reelfren.net/drama/reelygo/abc-slug", None),
        ("https://reelfren.net/drama/reelygo/", None),
        ("https://reelfren.net/sitemaps/reelygo-en-1.xml", None),
        ("https://example.com/drama/reelygo/10950", None),
    ],
)
def test_external_id_is_the_bare_numeric_id(url: str, expected: str | None) -> None:
    assert reelygo.external_id_from_url(url) == expected


def test_detail_url_always_asks_for_english_by_id() -> None:
    assert reelygo.detail_url("18687") == "https://reelfren.net/drama/reelygo/18687?lang=en"
    assert reelygo.is_detail_url(reelygo.detail_url("18687"))
    assert not reelygo.is_detail_url("https://reelfren.net/sitemaps/reelygo-en-1.xml")
    # Sitemaps hold ids only; reparse must not seed title-less records from them.
    assert reelygo.is_listing_url("https://reelfren.net/sitemaps/reelygo-en-1.xml") is False


# --- sitemap -----------------------------------------------------------------


def test_sitemap_fixture_yields_every_loc_once_including_slugless(fixture) -> None:
    records = reelygo.parse_listing(fixture("reelygo_sitemap_en"))
    assert [r.external_id for r in records] == FIXTURE_IDS
    for slugless in ("10950", "12513", "12699"):
        assert slugless in {r.external_id for r in records}
    assert all(r.url == reelygo.detail_url(r.external_id) for r in records)


SYNTHETIC_SITEMAP = b"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:xhtml="http://www.w3.org/1999/xhtml">
<url><loc>https://reelfren.net/drama/reelygo/5-five</loc>
  <xhtml:link rel="alternate" hreflang="es" href="https://reelfren.net/drama/reelygo/9001-cinco"/>
  <xhtml:link rel="alternate" hreflang="en" href="https://reelfren.net/drama/reelygo/5-five"/></url>
<url><loc>https://reelfren.net/drama/reelygo/5-five-renamed</loc></url>
<url><loc>https://reelfren.net/drama/reelygo/6</loc></url>
<url><loc>https://reelfren.net/drama/otherprov/7-seven</loc></url>
<url><loc>https://reelfren.net/watch/reelygo/8?ep=1</loc></url>
<url><loc> https://reelfren.net/drama/reelygo/10-ten </loc></url>
</urlset>"""


def test_sitemap_reads_loc_only_dedupes_and_ignores_other_providers() -> None:
    raw = RawDoc(url="https://reelfren.net/sitemaps/reelygo-en-1.xml", status=200,
                 headers={"content-type": "application/xml"}, body=SYNTHETIC_SITEMAP)
    ids = [r.external_id for r in reelygo.parse_listing(raw)]
    # 9001 exists only as an xhtml:link alternate (another language): not taken.
    # 5 appears under two slugs: one title. 7 is another provider; 8 is a player.
    assert ids == ["5", "6", "10"]


# --- detail ------------------------------------------------------------------


def test_detail_18687(d18687) -> None:
    assert d18687.external_id == "18687"
    assert d18687.title == "His Lingering Love"
    assert d18687.synopsis and d18687.synopsis.startswith("Five years ago, University of Chicago")
    assert d18687.episode_count == 65
    assert d18687.url == "https://reelfren.net/drama/reelygo/18687?lang=en"
    assert d18687.lang == "en"
    assert d18687.poster_url == DETAIL_18687_POSTER


def test_detail_publishes_no_cast_genres_rating_or_date(d18687) -> None:
    assert d18687.cast == []
    assert d18687.tags == []
    assert d18687.rating is None and d18687.rating_votes is None
    assert d18687.year is None and d18687.released_at is None
    assert d18687.locale_key is None
    assert d18687.completed is None


def test_detail_episode_rows_come_from_the_flight_videos(d18687) -> None:
    episodes = d18687.episodes
    assert len(episodes) == 65 == d18687.episode_count
    assert [e.number for e in episodes] == list(range(1, 66))
    assert episodes[0].external_id == "18687-ep-1"
    assert episodes[-1].external_id == "18687-ep-65"
    # Nothing beyond the number is published usefully, and no URL is ever kept.
    for episode in episodes:
        assert episode.duration_ms is None
        assert episode.is_free is None
        assert episode.still_url is None
        assert episode.name is None


def test_japanese_title_in_the_english_sitemap_is_recorded_as_served(d10950) -> None:
    """10950 is listed in reelygo-en and fetched with ?lang=en, yet its title is
    Japanese. Recorded verbatim with the page's own label; never 'detected'."""
    assert d10950.external_id == "10950"
    assert d10950.title == JA_TITLE
    assert d10950.lang == "en"
    assert d10950.synopsis is None, "an empty description is absent, not ''"
    assert d10950.episode_count == 54
    assert len(d10950.episodes) == 54
    assert d10950.poster_url == DETAIL_10950_POSTER
    assert d10950.url == "https://reelfren.net/drama/reelygo/10950?lang=en"


def test_the_website_block_is_never_mistaken_for_the_series(fixture) -> None:
    raw = fixture("reelygo_detail_18687")
    types = [b.get("@type") for b in reelfren.ld_blocks(raw)]
    assert types.count("TVSeries") == 1
    assert "WebSite" in types
    assert reelygo.parse_detail(raw).title != "ReelFren"


def test_no_video_url_reaches_the_record(fixture) -> None:
    record = reelygo.parse_detail(fixture("reelygo_detail_18687"))
    blob = repr(record)
    assert "/watch/" not in blob
    assert ".m3u8" not in blob and ".mp4" not in blob


def test_flight_detail_matches_provider_and_id(fixture) -> None:
    raw = fixture("reelygo_detail_18687")
    detail, lang = reelfren.flight_detail(raw, "reelygo", "18687")
    assert detail is not None and detail["id"] == "18687"
    assert len(detail["videos"]) == detail["episodes"] == 65
    assert lang == "en"
    assert reelfren.flight_detail(raw, "reelygo", "99999") == (None, None)
    assert reelfren.flight_detail(raw, "otherprov", None) == (None, None)


def test_a_page_with_no_structured_data_raises_rather_than_inventing() -> None:
    raw = RawDoc(url="https://reelfren.net/drama/reelygo/1?lang=en", status=200,
                 headers={"content-type": "text/html"}, body=b"<html><body>hi</body></html>")
    with pytest.raises(reelygo.NoStructuredData):
        reelygo.parse_detail(raw)


# --- posters -----------------------------------------------------------------


def _proxy(original: str) -> str:
    suffix = base64.urlsafe_b64encode(original.encode()).decode().rstrip("=")
    return f"https://go.nunodrama.my.id/p/telegram_chan_123/bf084c7582fb5369.{suffix}"


def test_poster_proxy_decodes_to_the_original() -> None:
    original = "https://hwfreepubcf.titianpte.net/playlet/1_a.jpg"
    assert reelygo.decode_poster(_proxy(original)) == original


@pytest.mark.parametrize(
    "url",
    [
        # Decodes, but not to https.
        "http://insecure.example/x.jpg",
        "javascript:alert(1)",
        "not a url at all",
    ],
)
def test_poster_that_does_not_decode_to_https_is_kept_as_given(url: str) -> None:
    proxied = _proxy(url)
    assert reelygo.decode_poster(proxied) == proxied


def test_poster_other_shapes_are_kept_as_given() -> None:
    plain = "https://cdn.example/poster.jpg"
    assert reelygo.decode_poster(plain) == plain
    garbage = "https://go.nunodrama.my.id/p/chan/abc.!!!notbase64!!!"
    assert reelygo.decode_poster(garbage) == garbage
    undecodable = "https://go.nunodrama.my.id/p/chan/abc.____________"
    assert reelygo.decode_poster(undecodable) == undecodable
    assert reelygo.decode_poster(None) is None
    assert reelygo.decode_poster("") is None


# --- classification ----------------------------------------------------------

CF_INTERSTITIAL = (
    b"<!DOCTYPE html><html lang=\"en-US\"><head><title>Just a moment...</title>"
    b"<meta http-equiv=\"refresh\" content=\"360\"></head><body>"
    b"<script>(function(){window._cf_chl_opt={cvId: '3'};"
    b"var a=document.createElement('script');"
    b"a.src='/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1?ray=x';"
    b"})();</script></body></html>"
)


def _doc(status: int, body: bytes = b"x", url: str | None = None,
         ctype: str = "text/html; charset=UTF-8") -> RawDoc:
    return RawDoc(url=url or "https://reelfren.net/drama/reelygo/18687?lang=en",
                  status=status, headers={"content-type": ctype}, body=body)


def test_the_measured_403_interstitial_is_a_challenge() -> None:
    assert reelygo.classify(_doc(403, CF_INTERSTITIAL)) is Verdict.CHALLENGE


def test_a_200_interstitial_is_a_challenge_not_an_empty_page() -> None:
    assert reelygo.classify(_doc(200, CF_INTERSTITIAL)) is Verdict.CHALLENGE
    # Even at a sitemap URL, where an "empty catalogue" would otherwise result.
    xml_url = "https://reelfren.net/sitemaps/reelygo-en-1.xml"
    assert reelygo.classify(_doc(200, CF_INTERSTITIAL, url=xml_url)) is Verdict.CHALLENGE
    bare = b"<html><body><script src='/cdn-cgi/challenge-platform/x'></script></body></html>"
    assert reelygo.classify(_doc(200, bare)) is Verdict.CHALLENGE


def test_a_healthy_page_with_cloudflare_beacon_is_still_ok(fixture) -> None:
    """Cloudflare injects a challenge-platform beacon into healthy pages too;
    that alone must not turn a real detail page into a challenge."""
    raw = fixture("reelygo_detail_18687")
    beacon = b"<script src=\"/cdn-cgi/challenge-platform/scripts/jsd/main.js\"></script>"
    injected = RawDoc(url=raw.url, status=200, headers=raw.headers,
                      body=raw.body.replace(b"</body>", beacon + b"</body>", 1))
    assert b"challenge-platform" in injected.body
    assert reelygo.classify(injected) is Verdict.OK


def test_real_fixtures_classify_ok(fixture) -> None:
    for name in ("reelygo_detail_18687", "reelygo_detail_10950_ja", "reelygo_sitemap_en"):
        assert reelygo.classify(fixture(name)) is Verdict.OK, name


def test_status_verdicts() -> None:
    assert reelygo.classify(_doc(404)) is Verdict.NOT_FOUND
    assert reelygo.classify(_doc(429)) is Verdict.RATE_LIMITED
    assert reelygo.classify(_doc(503)) is Verdict.CHALLENGE
    assert reelygo.classify(_doc(500)) is Verdict.ERROR
    assert reelygo.classify(_doc(0)) is Verdict.ERROR
    assert reelygo.classify(_doc(200, b"")) is Verdict.EMPTY


def test_html_without_structured_data_and_xml_without_urls_are_empty() -> None:
    assert reelygo.classify(_doc(200, b"<html><body>changed</body></html>")) is Verdict.EMPTY
    xml_url = "https://reelfren.net/sitemaps/reelygo-en-1.xml"
    assert reelygo.classify(
        _doc(200, b"<?xml version='1.0'?><nothing/>", url=xml_url, ctype="application/xml")
    ) is Verdict.EMPTY


# --- discovery ---------------------------------------------------------------

INDEX = """<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<sitemap><loc>https://reelfren.net/sitemaps/static.xml</loc></sitemap>
<sitemap><loc>https://reelfren.net/sitemaps/reelygo-en-1.xml</loc></sitemap>
<sitemap><loc>https://reelfren.net/sitemaps/reelygo-en-2.xml</loc></sitemap>
<sitemap><loc>https://reelfren.net/sitemaps/reelygo-es-1.xml</loc></sitemap>
<sitemap><loc>https://reelfren.net/sitemaps/otherprov-en-1.xml</loc></sitemap>
</sitemapindex>"""


def _urlset(*paths: str) -> str:
    rows = "".join(f"<url><loc>https://reelfren.net{p}</loc></url>" for p in paths)
    return f'<?xml version="1.0"?><urlset>{rows}</urlset>'


class _Result:
    def __init__(self, doc: RawDoc, verdict: Verdict) -> None:
        self.doc, self.verdict = doc, verdict

    @property
    def ok(self) -> bool:
        return self.verdict is Verdict.OK


class _Fetcher:
    """Serves canned bodies through the adapter's own classifier, as the real
    Fetcher does; a URL not listed answers with `missing_status`."""

    def __init__(self, pages: dict[str, str], missing_status: int = 404,
                 missing_body: bytes = b"") -> None:
        self.pages = pages
        self.missing_status, self.missing_body = missing_status, missing_body
        self.requested: list[str] = []
        self.verdicts: dict[str, int] = {}

    def get(self, url: str, classify=None) -> _Result:
        self.requested.append(url)
        body = self.pages.get(url)
        if body is None:
            doc = RawDoc(url=url, status=self.missing_status, headers={},
                         body=self.missing_body)
        else:
            doc = RawDoc(url=url, status=200, headers={"content-type": "application/xml"},
                         body=body.encode())
        verdict = (classify or reelygo.classify)(doc)
        self.verdicts[str(verdict)] = self.verdicts.get(str(verdict), 0) + 1
        return _Result(doc, verdict)


class _Ctx:
    def __init__(self, fetcher, *, max_items: int = 0, watermark: str | None = None,
                 known_ids: set[str] | None = None,
                 stale_order: dict[str, int] | None = None) -> None:
        self.fetcher = fetcher
        self.max_items = max_items
        self.watermark = watermark
        self.known_ids = None if known_ids is None else set(known_ids)
        self.stale_order = stale_order
        self.state: dict = {}
        self.marks: list[str] = []

    def set_watermark(self, value: str) -> None:
        self.marks.append(value)

    def progress(self, *a, **k) -> None:
        pass

    def cancelled(self) -> bool:
        return False


@pytest.fixture
def pages(fixture) -> dict[str, str]:
    return {
        "https://reelfren.net/sitemap.xml": INDEX,
        "https://reelfren.net/sitemaps/reelygo-en-1.xml":
            fixture("reelygo_sitemap_en").body.decode(),
        # Page 2 repeats one id from page 1 under another slug, and adds two.
        "https://reelfren.net/sitemaps/reelygo-en-2.xml": _urlset(
            "/drama/reelygo/18687-renamed", "/drama/reelygo/20001-new", "/drama/reelygo/7",
        ),
        "https://reelfren.net/sitemaps/reelygo-es-1.xml": _urlset("/drama/reelygo/30000-es"),
        "https://reelfren.net/sitemaps/otherprov-en-1.xml": _urlset("/drama/otherprov/40000"),
    }


ALL_IDS = [*FIXTURE_IDS, "20001", "7"]


def test_full_discovery_reads_only_this_providers_english_sitemaps(pages) -> None:
    fetcher = _Fetcher(pages)
    ctx = _Ctx(fetcher)
    refs = list(reelygo.discover(ctx, Mode.FULL))

    assert [r.external_id for r in refs] == ALL_IDS
    assert all(r.url == reelygo.detail_url(r.external_id) for r in refs)
    assert "https://reelfren.net/sitemaps/reelygo-es-1.xml" not in fetcher.requested
    assert "https://reelfren.net/sitemaps/otherprov-en-1.xml" not in fetcher.requested
    assert "https://reelfren.net/sitemaps/static.xml" not in fetcher.requested
    assert not any("/api/" in u for u in fetcher.requested)
    assert ctx.marks == ["20001"], "watermark is the highest id, not the first"
    assert ctx.state["catalogue_estimate"] == len(ALL_IDS)


def test_full_discovery_respects_max_items(pages) -> None:
    ctx = _Ctx(_Fetcher(pages), max_items=3)
    refs = list(reelygo.discover(ctx, Mode.FULL))
    assert [r.external_id for r in refs] == FIXTURE_IDS[:3]


def test_full_discovery_ignores_known_ids(pages) -> None:
    ctx = _Ctx(_Fetcher(pages), known_ids=set(ALL_IDS))
    assert len(list(reelygo.discover(ctx, Mode.FULL))) == len(ALL_IDS)


def test_incremental_skips_known_ids_and_puts_the_newest_first(pages) -> None:
    known = set(ALL_IDS) - {"20001", "7", "10950"}
    ctx = _Ctx(_Fetcher(pages), known_ids=known)
    refs = list(reelygo.discover(ctx, Mode.INCREMENTAL))
    assert [r.external_id for r in refs] == ["20001", "10950", "7"]
    assert ctx.state["skipped_known"] == len(known)
    assert ctx.marks == ["20001"], "watermark counts skipped ids too"


def test_incremental_with_everything_known_hands_over_nothing(pages) -> None:
    ctx = _Ctx(_Fetcher(pages), known_ids=set(ALL_IDS))
    assert list(reelygo.discover(ctx, Mode.INCREMENTAL)) == []
    assert ctx.state["skipped_known"] == len(ALL_IDS)


def test_incremental_cap_counts_refs_handed_over_not_ids_skipped(pages) -> None:
    known = set(ALL_IDS) - {"20001", "18687", "10950", "7"}
    ctx = _Ctx(_Fetcher(pages), known_ids=known, max_items=2)
    refs = list(reelygo.discover(ctx, Mode.INCREMENTAL))
    assert [r.external_id for r in refs] == ["20001", "18687"]


def test_incremental_stale_titles_follow_new_ones_longest_unseen_first(pages) -> None:
    known = set(ALL_IDS) - {"20001", "100", "101"}
    ctx = _Ctx(_Fetcher(pages), known_ids=known, stale_order={"101": 0, "100": 1})
    refs = list(reelygo.discover(ctx, Mode.INCREMENTAL))
    assert [r.external_id for r in refs] == ["20001", "101", "100"]


def test_incremental_falls_back_to_the_watermark_only_without_known_ids(pages) -> None:
    ctx = _Ctx(_Fetcher(pages), watermark="18687")
    assert [r.external_id for r in reelygo.discover(ctx, Mode.INCREMENTAL)] == ["20001"]

    # An empty set is an answer ("nothing is fresh"), not an absence.
    ctx = _Ctx(_Fetcher(pages), watermark="18687", known_ids=set())
    assert len(list(reelygo.discover(ctx, Mode.INCREMENTAL))) == len(ALL_IDS)


def test_an_unreadable_index_fails_rather_than_guessing_the_first_shard(pages) -> None:
    """Only the index says how many shards exist; reading -1 alone could be partial."""
    del pages["https://reelfren.net/sitemap.xml"]
    fetcher = _Fetcher(pages)
    with pytest.raises(reelygo.SitemapUnavailable, match="index"):
        list(reelygo.discover(_Ctx(fetcher), Mode.FULL))
    assert "https://reelfren.net/sitemaps/reelygo-en-1.xml" not in fetcher.requested


@pytest.mark.parametrize("mode", [Mode.FULL, Mode.INCREMENTAL])
def test_a_challenged_crawl_raises_instead_of_reporting_an_empty_catalogue(mode) -> None:
    """The blocker measured today: every URL is a 403 interstitial. Even an
    incremental run -- where zero refs is usually fine -- must fail visibly."""
    fetcher = _Fetcher({}, missing_status=403, missing_body=CF_INTERSTITIAL)
    with pytest.raises(reelygo.SitemapUnavailable, match="challenge"):
        list(reelygo.discover(_Ctx(fetcher), mode))
    assert fetcher.verdicts == {"challenge": 1}
    assert not any("/api/" in u for u in fetcher.requested)


def test_fetch_detail_uses_the_ref_url_or_the_id_only_english_page() -> None:
    from app.sources.base import Ref

    fetcher = _Fetcher({})
    ctx = _Ctx(fetcher)
    for ref in (Ref(external_id="42"),
                Ref(external_id="43", url="https://reelfren.net/drama/reelygo/43?lang=en")):
        with pytest.raises(reelygo.DetailUnavailable):
            reelygo.fetch_detail(ctx, ref)
    assert fetcher.requested == [
        "https://reelfren.net/drama/reelygo/42?lang=en",
        "https://reelfren.net/drama/reelygo/43?lang=en",
    ]


def test_end_to_end_sync_lands_both_fixtures_in_the_catalogue(tmp_path, fixture) -> None:
    """Discovery -> detail fetch -> parse -> ingest, through the real job code.
    The parser tests stop at SourceRecord; this checks the record survives the
    write: id, url, lang, poster and episode rows on the stored link."""
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from app.jobs.catalog import run_catalog_sync
    from app.jobs.context import RunContext
    from app.models import Base, Episode, Title, TitleSource

    detail_pages = {
        reelygo.detail_url("18687"): fixture("reelygo_detail_18687"),
        reelygo.detail_url("10950"): fixture("reelygo_detail_10950_ja"),
    }

    class _E2EFetcher(_Fetcher):
        def get(self, url: str, classify=None) -> _Result:
            raw = detail_pages.get(url)
            if raw is None:
                return super().get(url, classify)
            self.requested.append(url)
            # As the real Fetcher does, the doc carries the URL actually fetched.
            doc = RawDoc(url=url, status=200, headers=raw.headers, body=raw.body)
            return _Result(doc, (classify or reelygo.classify)(doc))

    fetcher = _E2EFetcher({
        "https://reelfren.net/sitemap.xml": INDEX,
        "https://reelfren.net/sitemaps/reelygo-en-1.xml": _urlset(
            "/drama/reelygo/18687-his-lingering-love", "/drama/reelygo/10950",
        ),
        "https://reelfren.net/sitemaps/reelygo-en-2.xml": _urlset(),
    })
    engine = create_engine(f"sqlite:///{tmp_path}/e2e.db", future=True)
    Base.metadata.create_all(engine)
    with Session(engine, future=True) as session:
        stats = run_catalog_sync(reelygo, session, RunContext(fetcher=fetcher), Mode.FULL)
        assert stats["created"] == 2 and stats["quarantined"] == 0

        links = {ts.external_id: ts for ts in session.scalars(select(TitleSource))}
        assert set(links) == {"18687", "10950"}
        assert links["18687"].url == "https://reelfren.net/drama/reelygo/18687?lang=en"
        assert links["18687"].lang == "en"
        assert links["18687"].poster_url == DETAIL_18687_POSTER

        title = session.get(Title, links["10950"].title_id)
        assert title.primary_title == JA_TITLE
        assert title.episode_count == 54
        episodes = session.scalars(
            select(Episode).where(Episode.title_id == links["18687"].title_id)
        ).all()
        assert sorted(e.number for e in episodes) == list(range(1, 66))


def test_preflight_and_roster_do_nothing() -> None:
    assert reelygo.preflight(object()) is None
    assert reelygo.roster(object()) is None


# --- review follow-ups -------------------------------------------------------


def test_a_missing_child_sitemap_fails_the_scan_instead_of_publishing_a_partial_one(pages) -> None:
    del pages["https://reelfren.net/sitemaps/reelygo-en-2.xml"]
    ctx = _Ctx(_Fetcher(pages))
    with pytest.raises(reelygo.SitemapUnavailable, match="reelygo-en-2"):
        list(reelygo.discover(ctx, Mode.INCREMENTAL))
    assert ctx.marks == []


def test_sitemaps_with_no_provider_titles_fail_the_scan(pages) -> None:
    pages["https://reelfren.net/sitemaps/reelygo-en-1.xml"] = _urlset("/drama/otherprov/1")
    pages["https://reelfren.net/sitemaps/reelygo-en-2.xml"] = _urlset()
    with pytest.raises(reelygo.SitemapUnavailable, match="no reelygo titles"):
        list(reelygo.discover(_Ctx(_Fetcher(pages)), Mode.INCREMENTAL))


def test_a_detail_page_without_ld_json_but_with_flight_detail_is_ok_so_it_is_archived(fixture) -> None:
    import re as _re

    raw = fixture("reelygo_detail_18687")
    body = _re.sub(
        rb'<script[^>]*type="application/ld\+json"[^>]*>.*?</script>', b"", raw.body, flags=_re.S
    )
    from app.sources.reelfren import ld_blocks
    assert ld_blocks(RawDoc(url=raw.url, status=200, headers={}, body=body)) == []
    stripped = RawDoc(url=raw.url, status=200, headers=raw.headers, body=body)
    assert reelygo.parse_detail(stripped).title == "His Lingering Love"
    assert reelygo.classify(stripped) is Verdict.OK


def test_a_tvseries_block_for_another_title_is_rejected(fixture) -> None:
    raw = fixture("reelygo_detail_18687")
    body = raw.body.replace(
        b'"url":"https://reelfren.net/drama/reelygo/18687-his-lingering-love"',
        b'"url":"https://reelfren.net/drama/reelygo/99999-other"',
    )
    assert body != raw.body
    swapped = RawDoc(url=raw.url, status=200, headers=raw.headers, body=body)
    with pytest.raises(reelfren.NoStructuredData, match="99999"):
        reelygo.parse_detail(swapped)


def test_fetch_detail_rejects_a_redirect_to_another_title(fixture) -> None:
    from app.sources.base import Ref

    raw = fixture("reelygo_detail_18687")

    class _Landed(_Fetcher):
        def __init__(self, landed: str) -> None:
            super().__init__({})
            self.landed = landed

        def get(self, url: str, classify=None) -> _Result:
            self.requested.append(url)
            doc = RawDoc(url=self.landed, status=200, headers=raw.headers, body=raw.body)
            return _Result(doc, (classify or reelygo.classify)(doc))

    ok = reelygo.fetch_detail(
        _Ctx(_Landed("https://reelfren.net/drama/reelygo/18687-renamed-slug?lang=en")),
        Ref(external_id="18687"),
    )
    assert ok.body == raw.body
    with pytest.raises(reelfren.NoStructuredData, match="landed on"):
        reelygo.fetch_detail(
            _Ctx(_Landed("https://reelfren.net/drama/reelygo/10950?lang=en")),
            Ref(external_id="18687"),
        )


def test_a_tvseries_block_for_another_provider_is_rejected(fixture) -> None:
    raw = fixture("reelygo_detail_18687")
    body = raw.body.replace(
        b'"url":"https://reelfren.net/drama/reelygo/18687-his-lingering-love"',
        b'"url":"https://reelfren.net/drama/dramabox/18687-his-lingering-love"',
    )
    assert body != raw.body
    with pytest.raises(reelfren.NoStructuredData, match="dramabox"):
        reelygo.parse_detail(RawDoc(url=raw.url, status=200, headers=raw.headers, body=body))
